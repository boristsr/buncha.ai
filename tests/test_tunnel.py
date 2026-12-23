"""Phase 3 tunnel integration test (§16.3 acceptance).

Runs the router, a mock engine, and the real agent client in one event loop, then
issues a proxied GET /v1/models through the tunnel via TunnelTransport. The last
test pins #168 gap 1: tombstoning a server (via its owner's account deletion) must
close the live agent socket, not wait for the agent's next handshake.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid

import httpx
import pytest
from fastapi import FastAPI, WebSocketDisconnect
from sqlmodel import select
from structlog.testing import capture_logs
from websockets.asyncio.client import connect

import live_uvicorn
from buncha_ai.auth.tokens import (
    generate_admin_token,
    generate_client_key,
    generate_tunnel_token,
    hash_token,
)
from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.logging_config import get_logger
from buncha_ai.main import app as router_app
from buncha_ai.models import (
    CLIENT_CANCELLED,
    UPSTREAM_TIMEOUT,
    AdminApiToken,
    ClientKey,
    ConnectMode,
    KeyPriority,
    RequestLog,
    Server,
    ServerModel,
    ServerStatus,
    ShareScope,
    User,
)
from buncha_ai.proxy.body_limit import ANSWER_TOO_LARGE, AnswerBufferOverflow
from buncha_ai.routing.log_writer import flush_logs
from buncha_ai.routing.metrics import metrics_registry
from buncha_ai.routing.scheduler import scheduler_registry
from buncha_ai.security import hash_password
from buncha_ai.tunnel import endpoint
from buncha_ai.tunnel.protocol import CROSS_TUNNEL_DROP, HOP_BY_HOP, b64d, b64e
from buncha_ai.tunnel.registry import TunnelConnection, registry
from buncha_ai.tunnel.transport import TunnelHeadTimeout, TunnelTransport, _TunnelByteStream
from buncha_ai_tunnel.client import DROP_TO_ENGINE, connect_and_run

# Long set (#354): 6.8 s measured — each test pays real argon2 hashes and waits on real router timers.
pytestmark = pytest.mark.slow


ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


@contextlib.contextmanager
def _response_cap(limit: int):
    """Lower the answer-side cap (#266) for the requests a test makes inside it.

    Boot-only in production, so a test sets the attribute directly; restored afterwards because the
    suite shares one settings object and every later test reads the default 64 MiB.
    """
    settings = get_settings()
    prev = settings.max_response_body_bytes
    settings.max_response_body_bytes = limit
    try:
        yield
    finally:
        settings.max_response_body_bytes = prev


# A stand-in for a privately hosted inference engine (only /v1/models needed here).
engine_app = FastAPI()


@engine_app.get("/v1/models")
async def _models():
    return {"object": "list", "data": [{"id": "mock-model", "object": "model", "owned_by": "test"}]}


# Aliased to the helper that reads the port back from the socket uvicorn bound (#939): the servers a test
# needs are still started by the test, it just stops picking numbers nothing held afterwards.
_start = live_uvicorn.start


async def test_tunnel_round_trip_models():

    engine_server = await _start(engine_app)
    engine_port = engine_server.port
    router_server = await _start(router_app)
    router_port = router_server.port
    agent_task = None

    try:
        # Register a tunnel server owned by the bootstrap admin.
        token = generate_tunnel_token()
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None
            server = Server(
                owner_id=admin.id,
                name="tunnel-test",
                connect_mode=ConnectMode.tunnel,
                engine_url=f"http://127.0.0.1:{engine_port}",
                tunnel_token_hash=hash_token(token),
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            server_id = server.id

        # The real agent connects outbound to the router's /tunnel endpoint.
        agent_task = asyncio.create_task(
            connect_and_run(
                f"ws://127.0.0.1:{router_port}/tunnel",
                token,
                f"http://127.0.0.1:{engine_port}",
            )
        )

        # Wait for the hello/welcome handshake to bring the server online.
        for _ in range(200):
            if registry.is_online(server_id):
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("agent never came online")

        # A proxied GET /v1/models round-trips: transport → tunnel → agent → engine.
        transport = TunnelTransport(server_id)
        async with httpx.AsyncClient(transport=transport, base_url="http://tunnel.invalid") as client:
            resp = await client.get("/v1/models")

        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "list"
        assert body["data"][0]["id"] == "mock-model"
    finally:
        if agent_task is not None:
            agent_task.cancel()
        await live_uvicorn.stop(engine_server, router_server, (None, agent_task))


async def test_tunnel_transport_offline_raises():
    # A server id with no live connection must surface a connect error, not hang.
    transport = TunnelTransport(server_id=999999)
    async with httpx.AsyncClient(transport=transport, base_url="http://tunnel.invalid") as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("/v1/models")


async def test_user_delete_closes_live_tunnel_socket():
    """#168 gap 1: deleting an account closes its servers' live agent sockets at once.

    The agent is online when the admin deletes the owning user. `tombstone_server`
    (run by the user-delete cascade) closes the WS, so the endpoint's disconnect
    cleanup — unregister, fail_all, offline badge — runs immediately instead of the
    socket lingering until the agent's next handshake re-auth.
    """
    engine_server = await _start(engine_app)
    engine_port = engine_server.port
    router_server = await _start(router_app)
    router_port = router_server.port
    agent_task = None

    try:
        admin_raw = generate_admin_token()
        tunnel_raw = generate_tunnel_token()
        factory = get_session_factory()

        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            assert admin is not None
            session.add(AdminApiToken(
                user_id=admin.id, created_by=admin.id, name="gap1-tunnel",
                token_hash=hash_token(admin_raw),
            ))
            victim = User(
                username=f"tomb-victim-{uuid.uuid4().hex[:8]}",
                password_hash=hash_password("passw0rd123"),
            )
            session.add(victim)
            await session.commit()
            await session.refresh(victim)
            victim_id = victim.id

            server = Server(
                owner_id=victim_id,
                name=f"tomb-tunnel-{uuid.uuid4().hex[:8]}",
                connect_mode=ConnectMode.tunnel,
                engine_url=f"http://127.0.0.1:{engine_port}",
                tunnel_token_hash=hash_token(tunnel_raw),
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            server_id = server.id

        # The victim's agent connects and comes online.
        agent_task = asyncio.create_task(
            connect_and_run(
                f"ws://127.0.0.1:{router_port}/tunnel",
                tunnel_raw,
                f"http://127.0.0.1:{engine_port}",
            )
        )
        for _ in range(200):
            if registry.is_online(server_id):
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("agent never came online")

        # The admin deletes the account (real REST path, session-scoped cascade).
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{router_port}") as client:
            resp = await client.delete(
                f"/admin/api/v1/users/{victim_id}",
                headers={"Authorization": f"Bearer {admin_raw}"},
            )
            assert resp.status_code == 204

        # The tombstone closed the socket: the endpoint's finally unregisters the
        # connection, so the registry entry disappears rather than lingering closed.
        for _ in range(200):
            if registry.get(server_id) is None:
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("live tunnel socket was not closed by the tombstone")
        assert not registry.is_online(server_id)
    finally:
        if agent_task is not None:
            agent_task.cancel()
        await live_uvicorn.stop(engine_server, router_server, (None, agent_task))


def test_the_router_sets_the_tunnel_frame_cap_on_its_own_server(monkeypatch) -> None:
    """#268: the documented frame cap has to be the router's limit, not the ASGI server's default.

    `tunnel/protocol.py` declares `MAX_MESSAGE_BYTES` and `docs/api.md` tells operators it bounds a
    tunneled connection, but nothing passed it to the server: the limit that actually held was
    uvicorn's own `ws_max_size`, which equals the constant today by coincidence. A deployment started
    with `--ws-max-size 64MB` therefore removed the documented cap without saying so, and what was
    left refusing an oversized frame was the *reading peer's* limit — the agent's `max_size` — which
    is not a boundary, since a hand-written agent chooses its own framing. Asserting the kwarg is
    what keeps that from drifting back: the value must come from the protocol module.
    """
    from buncha_ai import main as main_module
    from buncha_ai.tunnel.protocol import MAX_MESSAGE_BYTES

    captured: dict = {}

    def fake_run(target: str, **kwargs: object) -> None:
        captured["target"] = target
        captured.update(kwargs)

    monkeypatch.setattr(main_module.uvicorn, "run", fake_run)
    # #287: `run` is now the entry point's dispatcher and reads `sys.argv`, so the assertion below belongs
    # to `serve`, the function that actually starts the server. `tests/test_restore_preflight.py` covers
    # the dispatcher handing off to it.
    main_module.serve()

    assert captured["ws_max_size"] == MAX_MESSAGE_BYTES == 16 * 1024 * 1024
    assert captured["target"] == "buncha_ai.main:app"


# --------------------------------------------------------------------------- error frames (#263)
class _FakeWs:
    """A tunnel peer that feeds `_receive_loop` queued frames and records what it sends back.

    The integration tests above drive `buncha_ai_tunnel.client.connect_and_run`, which only ever behaves:
    it answers every `req` with `res`/`res_data`, so it cannot produce the mis-shaped `error` frames
    this ticket is about. A hand-written agent can, and did during #106's pass.
    """

    def __init__(self, frames: list[dict | str]) -> None:
        # A str is sent as it is, so a test can hand the loop a frame that is not JSON at all.
        self._frames = [f if isinstance(f, str) else json.dumps(f) for f in frames]
        self.sent: list[dict] = []
        self.close_calls: list[tuple[int, str]] = []

    async def receive_text(self) -> str:
        if not self._frames:
            raise WebSocketDisconnect(code=1000)
        return self._frames.pop(0)

    async def send_json(self, msg: dict) -> None:
        self.sent.append(msg)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls.append((code, reason))


async def _drive(frames: list[dict | str], *, pendings: int) -> tuple[TunnelConnection, _FakeWs]:
    """A connection carrying `pendings` in-flight requests, driven through the receive loop.

    Both the pending requests and the loop must live on the caller's event loop — `new_pending()`
    binds its future to the running loop, so building it outside the loop the loop runs in would be
    a different connection from the one under test.
    """
    ws = _FakeWs(frames)
    conn = TunnelConnection(ws, server_id=4242)
    for _ in range(pendings):
        conn.new_pending()
    with contextlib.suppress(WebSocketDisconnect):  # the queued frames running out ends the loop
        await endpoint._receive_loop(conn, get_logger("tunnel-test"))
    return conn, ws


async def test_an_error_frame_fails_only_the_request_it_names() -> None:
    """#263: one frame must not take down the other requests multiplexed on the tunnel."""
    conn, ws = await _drive(
        [{"type": "error", "id": 1, "code": "engine_gone", "message": "nope"}], pendings=2
    )
    first, second = conn.pending[1], conn.pending[2]

    assert isinstance(first.head.exception(), ConnectionError)
    assert "engine_gone" in str(first.head.exception())
    assert first.error is first.head.exception()
    assert first.data_queue.get_nowait() is None, "the failed body ends with its sentinel"
    assert not second.head.done(), "the request the frame did not name is untouched"
    assert second.error is None
    assert second.data_queue.empty()
    assert len(conn.pending) == 2, "a refusal is not a teardown"
    assert ws.sent == [], "a well-shaped error frame needs no reply"


@pytest.mark.parametrize("frame", [
    {"type": "error", "code": "boom", "message": "no id at all"},
    {"type": "error", "id": None, "code": "boom", "message": "explicit null id"},
    {"type": "error", "id": 999, "code": "boom", "message": "an id this tunnel never issued"},
    {"type": "error", "id": "1", "code": "boom", "message": "an id that is not an integer"},
])
async def test_an_unattributed_error_frame_fails_nothing_and_is_logged(frame: dict) -> None:
    """The old fall-through: an id not in `pending` meant "fail everything" (#263).

    Every shape here used to answer 500 to both in-flight requests — other accounts' calls on a
    shared server — and release the queue slots they held. Now the frame is recorded and the
    connection carries on: an agent that names nothing this connection issued has told us about its
    own confusion, not about a request we can fail.
    """
    with capture_logs() as events:
        conn, ws = await _drive([frame], pendings=2)

    for pr in conn.pending.values():
        assert not pr.head.done(), f"{frame} must not fail an in-flight request"
        assert pr.error is None and pr.data_queue.empty()
    assert ws.sent == [], "an unattributed error frame gets nothing back"
    named = [e for e in events if e.get("event") == "tunnel_error_frame_unattributed"]
    assert len(named) == 1, f"the misbehaving agent must be visible: {[e.get('event') for e in events]}"
    assert named[0]["server_id"] == 4242
    assert named[0]["request_id"] == frame.get("id")
    assert named[0]["code"] == "boom"
    assert named[0]["pending"] == 2, "the line says how many requests were at risk"


async def test_an_error_frame_does_not_close_the_connection() -> None:
    """The frame is an agent's answer about one request, not a link failure.

    Teardown has its own paths — the silence timeout, and the endpoint's `finally` — both of which
    *should* fail everything. Confusing the two is what turned a single bad frame into the loss of a
    whole tunnel's traffic.
    """
    conn, ws = await _drive([{"type": "error", "code": "boom", "message": "no id"}], pendings=1)

    assert ws.close_calls == []
    assert not conn.closed


async def test_the_unknown_type_reply_names_the_frame_it_refused() -> None:
    """The router's own refusal must be correlatable (#263).

    The reply used to carry no id, so an agent that sent a `req` and got back an anonymous `error`
    had nothing to match it against. The id is echoed as it arrived — including a non-integer one,
    because the point is to say which of the agent's frames was unreadable, not to validate it.
    """
    conn, ws = await _drive([{"type": "bogus", "id": 7}, {"type": "nonsense"}], pendings=1)

    assert [m["code"] for m in ws.sent] == ["unknown_type", "unknown_type"]
    assert ws.sent[0]["id"] == 7
    assert ws.sent[1]["id"] is None, "a frame with no id is answered with no id"
    assert ws.sent[0]["message"] == "bogus"
    assert conn.pending and not conn.pending[1].head.done(), "refusing a frame keeps requests alive"


# --------------------------------------------------------------------------- capacity (#264)
async def _send_frame(ws, msg: dict) -> None:
    await ws.send(json.dumps(msg))


async def _send_response(ws, rid: int, status: int, headers: dict[str, str], payload: bytes) -> None:
    """A complete tunnel answer: header frame then one base64 body frame with `fin`."""
    await _send_frame(ws, {"type": "res", "id": rid, "status": status,
                           "headers": [[k, v] for k, v in headers.items()]})
    await _send_frame(ws, {"type": "res_data", "id": rid, "data": b64e(payload), "fin": True})


class _FakeAgent:
    """A tunnel peer that answers `req` frames however the test tells it to.

    `buncha_ai_tunnel.client.connect_and_run` only ever answers, so it cannot produce the failures these
    tests need; a hand-written agent can, and did during #106's pass. Discovery always gets a real
    model list, so the server is genuinely routable when the failure is issued — which is the point
    of #264: the row says the server works while it is burning the capacity it advertises.
    """

    def __init__(self, uri: str, token: str, model_id: str) -> None:
        self._uri = uri
        self._token = token
        self._model_id = model_id
        self.mode = "ok"  # "ok" | "error" | "die_mid_stream" | "huge_answer" | "hold"
        self.pre_frames: list[str] = []  # sent verbatim, right after the handshake
        # Every `req` frame as it arrived, headers included. What the *agent's* side of the wire sees is
        # the thing #950 has to prove: a caller's cookie that reaches this list reaches someone else's
        # engine one line later, and no router-side assertion would notice.
        self.requests: list[dict] = []
        # `cancel` ids the router sent us: an answer nobody is reading is supposed to be aborted,
        # so a test that refuses one has to be able to see the abort (#266).
        self.cancels: list[int] = []
        # The chat request `hold` mode left unanswered (#322): the router is only obliged to
        # abort *that* one, and discovery's refused probes produce cancels of their own.
        self.held: int | None = None
        self.holds: list[int] = []  # every one, for a run that holds more than one (#432)
        # What the agent claims its engine is. The router logs this value, so a test has to be able
        # to hand it something the router's own save surfaces would have refused (#275).
        self.hello_engine_url = "http://127.0.0.1:1"
        # Extra keys merged into the `hello` frame (#626). What an agent reports about its own build is
        # optional on the wire, so a test needs both halves of that: send the field, and send nothing.
        self.hello_extra: dict[str, object] = {}
        self.connected = asyncio.Event()
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        async with connect(self._uri, additional_headers={"Authorization": f"Bearer {self._token}"},
                           close_timeout=2) as ws:
            await _send_frame(ws, {"type": "hello", "engine_url": self.hello_engine_url,
                                   **self.hello_extra})
            welcome = json.loads(await ws.recv())
            if welcome.get("type") != "welcome":
                raise RuntimeError(f"tunnel handshake did not complete: {welcome}")
            for raw in self.pre_frames:
                await ws.send(raw)
            self.connected.set()
            while True:
                msg = json.loads(await ws.recv())
                mtype = msg.get("type")
                if mtype == "ping":
                    await _send_frame(ws, {"type": "pong", "ts": msg.get("ts")})
                elif mtype == "req":
                    await self._answer(ws, msg)
                elif mtype == "cancel":
                    self.cancels.append(msg.get("id"))
                # Anything else is ignored: this peer only owes answers to requests.

    async def _read_body(self, ws, rid: int) -> bytes:
        parts: list[bytes] = []
        while True:
            frame = json.loads(await ws.recv())
            if frame.get("type") != "req_data" or frame.get("id") != rid:
                continue
            parts.append(b64d(frame.get("data", "")))
            if frame.get("fin"):
                return b"".join(parts)

    async def _answer(self, ws, msg: dict) -> None:
        self.requests.append(msg)
        rid = msg["id"]
        await self._read_body(ws, rid)
        path = msg.get("path", "")
        if path.startswith("/v1/models"):
            listing = json.dumps({"object": "list", "data": [
                {"id": self._model_id, "object": "model", "owned_by": "mock"}]}).encode()
            await _send_response(ws, rid, 200, {"content-type": "application/json"}, listing)
            return
        if self.mode == "error":
            await _send_frame(ws, {"type": "error", "id": rid, "code": "engine_gone",
                                   "message": "engine refused"})
            return
        if self.mode == "die_mid_stream":
            await _send_frame(ws, {"type": "res", "id": rid, "status": 200,
                                   "headers": [["content-type", "text/event-stream"]]})
            await _send_frame(ws, {"type": "res_data", "id": rid, "fin": False,
                                   "data": b64e(b'data: {"choices":[{"delta":{"content":"par"}}]}\n\n')})
            await _send_frame(ws, {"type": "error", "id": rid, "code": "engine_gone",
                                   "message": "died mid-stream"})
            return
        if self.mode == "huge_answer":
            # One frame bigger than any cap would allow (#266). One rather than a flood on purpose:
            # a run of frames lets the router consume them as they arrive, which proves nothing about
            # the registry's unread-bytes bound. It stays far below the 16 MB frame cap, so this is
            # the answer cap being exercised, not the frame cap (#268).
            await _send_frame(ws, {"type": "res", "id": rid, "status": 200,
                                   "headers": [["content-type", "application/json"]]})
            await _send_frame(ws, {"type": "res_data", "id": rid, "fin": True,
                                   "data": b64e(b"y" * (4 * 1024 * 1024))})
            return
        if self.mode == "hold":
            # #322: a chat request gets no answer at all, so the router waits for a head that
            # never comes and the only thing that can end the attempt is its client going away.
            # Returning rather than sleeping is deliberate: this loop is what reads the router's
            # `cancel` frame, so blocking here would hide the very thing the test asserts. Other
            # routes are refused outright, as `error` does, because discovery probes them and a
            # held probe would leave the server unroutable for the whole run.
            if path.startswith("/v1/chat/completions"):
                self.held = rid  # so the test can name the request the router must abort
                self.holds.append(rid)
                return
            await _send_frame(ws, {"type": "error", "id": rid, "code": "engine_gone",
                                   "message": "not this route"})
            return
        completion = json.dumps({
            "id": "chatcmpl-fake", "object": "chat.completion", "model": self._model_id,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "served"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode()
        await _send_response(ws, rid, 200, {"content-type": "application/json"}, completion)


async def _tunnel_row(name: str, *, max_concurrent: int) -> tuple[int, str, str]:
    """A tunnel server its fake agent has brought online and that has discovered `model_id`.

    Returns (server_id, client key). `max_concurrent` is deliberately tiny: the ticket's burn needs
    the whole capacity to be one or two requests, so one leaked slot is the difference between a
    server that works and one that answers nothing.
    """
    token = generate_tunnel_token()
    raw_key = generate_client_key()
    factory = get_session_factory()
    async with factory() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        server = Server(
            owner_id=admin.id, name=name, connect_mode=ConnectMode.tunnel,
            engine_url="http://127.0.0.1:1", tunnel_token_hash=hash_token(token),
            max_concurrent=max_concurrent, share_scope=ShareScope.all,
        )
        session.add(server)
        session.add(ClientKey(
            user_id=admin.id, name=f"{name}-key", key_hash=hash_token(raw_key),
            key_prefix="sk-lr-tunnel", priority=KeyPriority.medium,
        ))
        await session.commit()
        await session.refresh(server)
        server_id = server.id
    return server_id, token, raw_key


async def _wait_online(server_id: int, model_id: str) -> None:
    for _ in range(200):
        factory = get_session_factory()
        async with factory() as session:
            sm = (await session.exec(
                select(ServerModel).where(ServerModel.model_id == model_id)
            )).first()
        if registry.is_online(server_id) and sm is not None:
            return
        await asyncio.sleep(0.05)
    raise RuntimeError(f"tunnel server {server_id} never became routable for {model_id}")


async def _active(server_id: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = await session.get(Server, server_id)
        assert server is not None
    return scheduler_registry.get(server).active


async def _rows(model_requested: str) -> list[RequestLog]:
    await flush_logs()
    factory = get_session_factory()
    async with factory() as session:
        return list((await session.exec(
            select(RequestLog).where(RequestLog.model_requested == model_requested)
        )).all())


async def test_a_tunnel_head_that_never_arrives_fails_after_the_configured_wait() -> None:
    """The wait is honoured, not merely stored: silence ends the attempt at the configured number.

    #432's other half — a number a test can move is a number the code reads. An engine that answers in
    one piece sends no head until its completion exists, so an agent that accepts a request and says
    nothing is exactly the shape this window exists to survive, and it still has to be survivable: the
    failure arrives in httpx's vocabulary, on the dispatch loop's `except httpx.HTTPError` arm, rather
    than hanging the attempt until the read timeout or the caller leaves.
    """
    settings = get_settings()
    original = settings.tunnel_head_timeout_s
    settings.tunnel_head_timeout_s = 0.05
    ws = _FakeWs([])
    conn = TunnelConnection(ws, server_id=78)
    await registry.register(conn)
    try:
        transport = TunnelTransport(78)
        started = time.monotonic()
        with pytest.raises(httpx.ConnectTimeout) as caught:
            await asyncio.wait_for(
                transport.handle_async_request(
                    httpx.Request("POST", "http://tunnel.invalid/v1/chat/completions")
                ),
                timeout=5.0,
            )
        elapsed = time.monotonic() - started
    finally:
        settings.tunnel_head_timeout_s = original
        registry.unregister(78, conn)

    assert elapsed < 1.0, f"the attempt gave up after {elapsed:.2f}s, not at its configured 0.05s"
    assert "head timeout" in str(caught.value), "the row says which wait ran out, not just 'failed'"
    assert conn.pending == {}, "the abandoned request is dropped, not left multiplexed on the tunnel"
    # #432: the name is the contract the dispatch loop reads. Subclassing `ConnectTimeout` keeps the
    # attempt in the arm that charges its slot back, and the named type is how that arm knows this
    # failure is a window expiring on an engine that is still working rather than a link that is gone.
    assert isinstance(caught.value, TunnelHeadTimeout), type(caught.value)
    assert caught.value.head_timeout_s == 0.05, (
        "the exception does not carry the window it expired on, so the caller's refusal would quote "
        "whatever the setting says now instead of the number this request was held to")


async def test_a_tunnel_failure_is_reported_as_a_transport_error() -> None:
    """#264: the exception *type* was the whole bug.

    The registry says "the link is gone" with a builtin `ConnectionError`, and the dispatch loop's
    failure branch — the one that charges the queue slot back — reads `httpx.HTTPError`. A builtin
    error skipped it, which cost three things at once: the leaked slot, uvicorn's plaintext 500
    instead of the router's envelope, and no failure row. This asserts the transport's own contract:
    what leaves this transport is httpx's vocabulary, whatever the tunnel said.
    """
    ws = _FakeWs([])
    conn = TunnelConnection(ws, server_id=77)
    await registry.register(conn)
    transport = TunnelTransport(77)
    call = asyncio.create_task(
        transport.handle_async_request(httpx.Request("POST", "http://tunnel.invalid/v1/chat/completions"))
    )
    try:
        for _ in range(100):
            if conn.pending:
                break
            await asyncio.sleep(0.01)
        assert conn.pending, "the request is multiplexed before its answer is awaited"
        pending = next(iter(conn.pending.values()))
        pending.head.set_exception(ConnectionError("tunnel error engine_gone: nope"))

        with pytest.raises(httpx.HTTPError) as caught:
            await call
    finally:
        registry.unregister(77, conn)

    assert isinstance(caught.value, httpx.ConnectError)
    assert "engine_gone" in str(caught.value), "the agent's reason still reaches the log line"
    assert isinstance(caught.value.__cause__, ConnectionError), "the link failure stays traceable"
    assert conn.pending == {}, "a failed request is dropped, not left multiplexed on the tunnel"
    assert any(m.get("type") == "cancel" for m in ws.sent), "the agent is told to abort it"


async def test_a_tunnel_body_that_dies_mid_flight_is_a_read_error() -> None:
    """The mid-stream arm of the same contract: partial output, then an httpx read error.

    `_sse_stream` catches anything the body raises to build the terminal frame, so this path never
    leaked a slot — but it did speak a different exception type from a direct-mode stream dying at
    the same point, and the tunnel should not be a special case downstream (#264).
    """
    ws = _FakeWs([])
    conn = TunnelConnection(ws, server_id=78)
    pending = conn.new_pending()
    pending.data_queue.put_nowait(b'data: {"partial":true}\n\n')
    pending.error = ConnectionError("tunnel error engine_gone: mid-stream")
    pending.data_queue.put_nowait(None)  # the sentinel that ends the body

    chunks: list[bytes] = []
    with pytest.raises(httpx.HTTPError) as caught:
        async for chunk in _TunnelByteStream(pending, conn):
            chunks.append(chunk)

    assert chunks == [b'data: {"partial":true}\n\n'], "output already delivered is not withdrawn"
    assert isinstance(caught.value, httpx.ReadError)
    assert isinstance(caught.value.__cause__, ConnectionError)


def test_a_dying_stream_tells_the_caller_the_kind_and_not_the_agents_words() -> None:
    """#613's rule on the one refusal it did not reach: the terminal frame's message.

    A stream that dies after its response has begun has no status line left to change, so the
    caller's answer is this frame rather than a 502 envelope — and it interpolated the exception.
    On a tunnel that is ``httpx.ReadError("tunnel body failed for server 78: tunnel error
    engine_gone: mid-stream")``: an internal server id and the agent's own wording, on a
    caller-facing surface, which is what #206 and #289 both rule out.

    The frame still ships and still carries `stream_error` — this changes its message only, and the
    in-process proof in `test_a_stream_that_dies_mid_flight_ends_with_the_wires_terminal_frame` is
    what shows a real client still receives it.
    """
    from buncha_ai.proxy.wire import _sse_error_event

    leaked = ConnectionError("tunnel body failed for server 78: tunnel error engine_gone: mid-stream")
    frame = _sse_error_event(httpx.ReadError(str(leaked))).decode()
    assert "78" not in frame, f"the terminal frame carried a server id: {frame}"
    assert "engine_gone" not in frame, f"the terminal frame carried the agent's own wording: {frame}"
    assert "mid-stream" in frame, f"the kind of failure has to be named: {frame}"

    # Every failure names its kind, and none of them quotes the exception. `ConnectError` is in this
    # table to pin that it gets the *mid-stream* sentence: this frame exists only once the engine has
    # begun answering, so a pre-answer wording ("the engine could not be reached", which is
    # `_transport_failure_error`'s to use on the refusal that still has a status line) would be false
    # by the time this sentence is written. The tunnel's own link death arrives as `ReadError` for
    # that same reason (#264), which is why the fallback is what a real tunnel failure reads as.
    for exc, expected in (
        (httpx.ReadTimeout("boom"), "inside the router's read window"),
        (httpx.ConnectError("boom"), "failed mid-stream"),
        (httpx.ReadError("tunnel body failed for server 78"), "failed mid-stream"),
    ):
        message = json.loads(
            _sse_error_event(exc).decode().removeprefix("data: ").strip()
        )["error"]["message"]
        assert expected in message, message
        assert "boom" not in message and "78" not in message, message


async def test_a_failed_tunnel_request_does_not_burn_its_server_capacity() -> None:
    """The ticket's burn sequence, in process: refuse once, then be served again.

    Before the fix the middle row of this test was the whole outage: two requests held the server's
    capacity past the client's timeout, an agent reconnect was not enough to recover it, and only
    editing the server (which rebuilds its queue) or restarting the router freed the slot.
    `queue_wait_timeout_s` is shortened so a leak surfaces as a 504 in two seconds instead of
    hanging on the 60 s default.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, key = await _tunnel_row("tunnel-burn", max_concurrent=1)
    model = f"burn-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    settings = get_settings()
    original_timeout = settings.queue_wait_timeout_s
    agent.start()

    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)
        assert await _active(server_id) == 0, "a routable server starts with its capacity free"

        settings.queue_wait_timeout_s = 2.0
        agent.mode = "error"
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"}, timeout=30.0,
        ) as client:
            with capture_logs() as logs:
                refused = await client.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                )
            # The router's own vocabulary, not uvicorn's plaintext 500 with a traceback.
            assert refused.status_code == 502, refused.text
            assert refused.headers["content-type"].startswith("application/json")
            err = refused.json()["error"]
            assert err["type"] == "upstream_error", err
            # What the client is told is the *kind* of failure, not the agent's own wording (#613).
            # This line used to assert the agent's reason reached the caller, which is the leak #613
            # closed: the tunnel's refusal text carries an internal server id and the agent's message
            # verbatim, and #206 rules that what a shared machine's failures look like is not
            # disclosed through a caller's refusal.
            assert err["message"] == "Upstream request failed: the engine could not be reached", err
            assert "engine_gone" not in refused.text, "the agent's wording is not the caller's answer"

            # Taking it off the caller has to be a move from one surface to another, not into
            # nowhere, or the operator who has to fix the machine is worse off than the caller
            # ever was (#650). The attempt row at the foot of this test carries the *class* —
            # `transport_error`, a word about a category — so this log line is what carries the
            # fault. Being operator-facing, it names the machine and quotes the agent: #206
            # constrains the refusal, not the diagnosis.
            faults = [e for e in logs if e["event"] == "dispatch_transport_failure"]
            assert len(faults) == 1, [e["event"] for e in logs]
            assert faults[0]["server"] == "tunnel-burn" and faults[0]["model"] == model, faults[0]
            assert "engine_gone" in faults[0]["error"], faults[0]
            assert f"server {server_id}" in faults[0]["error"], faults[0]
            assert faults[0]["waited"] is False, "a dead tunnel is a link failure, not a wait"

            assert await _active(server_id) == 0, "the refused attempt must hand its slot back"

            agent.mode = "ok"
            served = await client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert served.status_code == 200, (
                f"the server read routable but answered nothing: {served.status_code} {served.text}"
            )
            assert served.json()["choices"][0]["message"]["content"] == "served"

        rows = await _rows(model)
        assert any(r.error_class == "transport_error" for r in rows), (
            f"the failure has to be visible on the Requests page: {[(r.status, r.error_class) for r in rows]}"
        )
        assert not any(r.status == 500 for r in rows), "no attempt may look like a router fault"
    finally:
        settings.queue_wait_timeout_s = original_timeout
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


async def test_a_tunnel_stream_that_dies_gives_its_slot_back() -> None:
    """A body that dies after the header frame is the same class of failure (#264).

    Output already delivered stays delivered, the turn ends with the wire's terminal error frame, and
    the next request is served — which is what proves the slot came back rather than the client
    simply having given up.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, key = await _tunnel_row("tunnel-midstream", max_concurrent=1)
    model = f"mid-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    settings = get_settings()
    original_timeout = settings.queue_wait_timeout_s
    agent.start()

    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)
        settings.queue_wait_timeout_s = 2.0
        agent.mode = "die_mid_stream"

        frames: list[str] = []
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"}, timeout=30.0,
        ) as client:
            with capture_logs() as logs:
                async with client.stream(
                    "POST", "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}], "stream": True},
                ) as resp:
                    assert resp.status_code == 200, "the header frame arrived, so the status line is sent"
                    async for line in resp.aiter_lines():
                        if line:
                            frames.append(line)

            assert any('"par"' in f for f in frames), f"partial output must reach the client: {frames}"
            terminal = [f for f in frames if '"error"' in f]
            assert terminal, f"a dying stream must end with the terminal error frame: {frames}"
            # What the caller is told, and what it is not (#650). The terminal frame is this stream's
            # whole refusal — the status line is already sent — and it used to interpolate the
            # exception, which on a tunnel is `tunnel body failed for server 78: tunnel error
            # engine_gone: …`: this server's id and this agent's own wording, on a caller-facing
            # surface (#206, #289). So: the kind is there, and neither of those two is, in any frame.
            said = json.loads(terminal[0].removeprefix("data: ").strip())["error"]["message"]
            assert said == "upstream stream failed: the connection to the engine failed mid-stream", said
            for frame in frames:
                assert f"server {server_id}" not in frame, f"a frame named the server: {frame}"
                assert "engine_gone" not in frame, f"a frame quoted the agent: {frame}"

            # The reason did not go with it (#650): the frame is the caller's, the log line is the
            # operator's, and this is the only place a mid-stream death says *which* machine and why
            # — `on_complete` writes the class (`stream_error`), which is a word about a category.
            died = [e for e in logs if e["event"] == "engine_stream_died"]
            assert len(died) == 1, [e["event"] for e in logs]
            assert died[0]["server"] == "tunnel-midstream" and died[0]["model"] == model, died[0]
            assert "engine_gone" in died[0]["error"], died[0]
            assert f"server {server_id}" in died[0]["error"], died[0]

            assert await _active(server_id) == 0, "the stream's slot is released when it ends"

            agent.mode = "ok"
            served = await client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert served.status_code == 200, f"capacity was not recovered: {served.status_code}"
    finally:
        settings.queue_wait_timeout_s = original_timeout
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


# --------------------------------------------------------------------------- malformed frames (#265)
# Each row: the frame the agent sends, the reply it should get (None = no reply), the log event
# that must record it, and the field that distinguishes the event. Every one of these is valid
# WebSocket text — they are only invalid against `tunnel/protocol.py`.
_BAD_FRAMES: list[tuple[dict | str, str | None, str, str | None]] = [
    ("hello there", "bad_frame", "tunnel_bad_frame", "not_json"),
    ("[1,2,3]", "bad_frame", "tunnel_bad_frame", "not_an_object"),
    ("", "bad_frame", "tunnel_bad_frame", "not_json"),
    ({"type": "res", "status": 200, "headers": []}, None, "tunnel_frame_unattributed", "res"),
    ({"type": "res", "id": 999, "status": 200, "headers": []}, None, "tunnel_frame_unattributed", "res"),
    ({"type": "res", "id": True, "status": 200, "headers": []}, None, "tunnel_frame_unattributed", "res"),
    ({"type": "res", "id": 1, "status": "200", "headers": []}, "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 200, "headers": "x"}, "bad_frame", "tunnel_bad_frame", "bad_head"),
    # An int that is not a status, and header bytes neither relay layer accepts (#960). Both used to
    # resolve the head and fail afterwards, while uvicorn was writing the caller's response: httpx
    # encodes header values as ASCII (`UnicodeEncodeError` out of `handle_async_request`, which is
    # #264's class — leaked slot, plaintext 500), and h11 rejects a value with CR or LF and a name
    # with a space with `LocalProtocolError`.
    ({"type": "res", "id": 1, "status": True, "headers": []}, "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 199, "headers": []}, "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 600, "headers": []}, "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 200, "headers": [["content\r-type", "x"]]},
     "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 200, "headers": [["content-type", "ok\r\nX-Injected: 1"]]},
     "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 200, "headers": [["content type", "x"]]},
     "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 200, "headers": [["", "x"]]},
     "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 200, "headers": [["content-type", "application/json; \u4f8b"]]},
     "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res", "id": 1, "status": 200, "headers": [["content-type", "a\x00b"]]},
     "bad_frame", "tunnel_bad_frame", "bad_head"),
    ({"type": "res_data", "id": 1, "data": 123}, "bad_frame", "tunnel_bad_frame", "bad_body"),
    ({"type": "res_data", "id": 1, "data": ["abc"]}, "bad_frame", "tunnel_bad_frame", "bad_body"),
    ({"type": "res_data", "id": 999, "data": "aGk=", "fin": True}, None, "tunnel_frame_unattributed", "res_data"),
    # Undecodable base64 survives: `b64d` discards non-alphabet characters, so this is an empty
    # body chunk rather than a fault. Recorded here so that behaviour is a decision, not a surprise.
    ({"type": "res_data", "id": 1, "data": "@@@@", "fin": False}, None, None, None),
]


@pytest.mark.parametrize("frame,reply,event,field", _BAD_FRAMES)
async def test_a_malformed_frame_is_refused_without_tearing_the_tunnel_down(
    frame: dict | str, reply: str | None, event: str | None, field: str | None
) -> None:
    """One bad frame used to read as its host going away (#265).

    `_receive_loop` dispatched frames with no validation, so `decode` raising, a missing `id`, a
    non-string `data` or a non-pair `headers` propagated into `tunnel_ws`'s `finally` — the same
    cleanup a real disconnect runs: close the socket, fail every multiplexed request, fail the
    server's queue, drop its pins, mark it offline, with #32's backoff behind that. Asserted here at
    the loop, and end to end below against a live server.
    """
    with capture_logs() as events:
        conn, ws = await _drive([frame], pendings=2)

    assert ws.close_calls == [] and not conn.closed, f"{frame} must not close the connection"
    for pr in conn.pending.values():
        assert not pr.head.done(), f"{frame} must not fail an in-flight request"
    if reply is None:
        assert ws.sent == [], f"{frame} gets no reply"
    else:
        assert len(ws.sent) == 1 and ws.sent[0]["code"] == reply, ws.sent
        assert ws.sent[0]["id"] == (frame.get("id") if isinstance(frame, dict) else None), ws.sent[0]
    named = [e for e in events if e.get("event") == event] if event else []
    if event is None:
        assert not [e for e in events if e.get("event") in ("tunnel_bad_frame", "tunnel_frame_unattributed")], events
    else:
        assert len(named) == 1, f"{frame} must be recorded once: {[e.get('event') for e in events]}"
        assert named[0]["server_id"] == 4242
        assert named[0][("reason" if event == "tunnel_bad_frame" else "frame_type")] == field


async def test_a_head_the_http_and_framing_layers_both_accept_still_resolves() -> None:
    """#960's guard is a relay bound, not a filter on the headers engines really send.

    A 429 with a retry window and a request id is the ordinary answer of a loaded engine: refusing it
    would cost more than the guard protects, so it is pinned here as the case that must stay open.
    """
    pairs = [["content-type", "application/json"], ["retry-after", "2"], ["x-request-id", "abc-1"]]
    with capture_logs() as events:
        conn, ws = await _drive(
            [{"type": "res", "id": 1, "status": 429, "headers": pairs}], pendings=1
        )

    assert conn.pending[1].head.result() == (429, [tuple(p) for p in pairs]), conn.pending[1].head
    assert ws.sent == [], f"an ordinary head drew a refusal: {ws.sent}"
    assert not [e for e in events if e.get("event") == "tunnel_bad_frame"], events


async def test_a_valid_answer_still_works_after_a_run_of_bad_frames() -> None:
    """The loop keeps serving: garbage first, then a real head and body for the pending request."""
    frames: list[dict | str] = [f for f, _, _, _ in _BAD_FRAMES]
    frames += [
        {"type": "res", "id": 1, "status": 200, "headers": [["content-type", "application/json"]]},
        {"type": "res_data", "id": 1, "data": b64e(b'{"ok":true}'), "fin": True},
    ]
    with capture_logs():
        conn, _ws = await _drive(frames, pendings=2)

    first, second = conn.pending[1], conn.pending[2]
    assert first.head.result() == (200, [("content-type", "application/json")])
    assert first.data_queue.get_nowait() == b'{"ok":true}'
    assert first.data_queue.get_nowait() is None
    assert not second.head.done(), "the other request is still waiting for its own answer"


async def test_garbage_frames_do_not_take_a_live_server_offline() -> None:
    """The ticket's evidence table, against a live server rather than a stub (#265).

    Each frame was sent while the server was online and routable, then one ordinary request was
    offered. Four of the eight variants used to kill the connection outright, and with it every
    multiplexed request, the server's pins, its learned warmth, and its online badge.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, key = await _tunnel_row("tunnel-garbage", max_concurrent=2)
    model = f"garbage-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    agent.pre_frames = [
        "hello there",
        "[1,2,3]",
        json.dumps({"type": "res", "status": 200, "headers": []}),
        json.dumps({"type": "res_data", "id": 1, "data": 123}),
        json.dumps({"type": "res_data", "id": 1, "data": "@@@@"}),
    ]
    agent.start()

    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"}, timeout=30.0,
        ) as client:
            served = await client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert served.status_code == 200, (
                f"a malformed frame took the host offline: {served.status_code} {served.text}"
            )
            assert served.json()["choices"][0]["message"]["content"] == "served"

        assert registry.is_online(server_id), "the tunnel must still be a live connection"
        factory = get_session_factory()
        async with factory() as session:
            row = await session.get(Server, server_id)
            assert row is not None and row.status == ServerStatus.online
    finally:
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


async def test_a_real_disconnect_still_tears_the_tunnel_down() -> None:
    """#265's other half: the teardown is kept for the event it is actually for.

    Refusing frames must not cost an operator the signal they read the dashboard for — "offline"
    means the host went away. The agent's socket closing is that event, and the endpoint's cleanup
    (unregister, fail everything in flight, offline badge) has to run exactly as before.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, _key = await _tunnel_row("tunnel-drop", max_concurrent=2)
    model = f"drop-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    agent.start()

    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)

        agent.task.cancel()  # the peer goes away for real
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(agent.task, timeout=5)
        # Both halves of the cleanup, in the order the endpoint does them: unregister first, then
        # the offline badge. Polling only the registry would race the status write.
        for _ in range(200):
            factory = get_session_factory()
            async with factory() as session:
                row = await session.get(Server, server_id)
            if registry.get(server_id) is None and row is not None and row.status is ServerStatus.offline:
                break
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError(
                f"a real disconnect did not tear the tunnel down: registry={registry.get(server_id)} "
                f"status={row.status if row is not None else None}"
            )
        assert not registry.is_online(server_id)
    finally:
        if agent.task is not None and not agent.task.done():
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


async def test_the_tunnel_hello_never_prints_its_credentials() -> None:
    """The agent names its own engine URL, so the startup line strips it (#275).

    A tunnel row's `engine_url` never passes the direct-mode guard — the agent dials the engine, not
    the router — so an agent pointed at `http://user:password@engine` reports a password in its
    `hello`, and `tunnel_connected` used to print it into the startup record, where a log shipper
    picks it up. The row is unaffected by the save-time guard; only the reporting changes.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, _key = await _tunnel_row("tunnel-hello", max_concurrent=2)
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, f"hello-{server_id}")
    agent.hello_engine_url = "http://agentuser:url-pass-7Gm2@127.0.0.1:1"
    agent.start()

    try:
        with capture_logs() as events:
            await asyncio.wait_for(agent.connected.wait(), timeout=15)

        rendered = json.dumps(events)
        assert "url-pass-7Gm2" not in rendered, rendered
        assert "agentuser" not in rendered, rendered
        connected = [e for e in events if e.get("event") == "tunnel_connected"]
        assert len(connected) == 1, [e.get("event") for e in events]
        assert connected[0]["engine_url"] == "http://127.0.0.1:1", connected[0]
        assert connected[0]["server_id"] == server_id
    finally:
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


async def test_the_two_kinds_of_silence_about_a_build_stay_apart() -> None:
    """An agent that reports its build, and an agent that predates the field, are different cards (#626).

    The tunnel host's build is not knowable from the router's side except by asking, so the record is
    whatever the `hello` frame says — which makes the *shape* of the absence the whole design. A stale
    agent that sends neither key must leave nothing to display (`None`, so the card shows no tag), and must
    not be rendered as `agent unknown`: an operator reading `unknown` goes looking for a build stamp that
    was never baked, on a host whose agent has never had one to read. The agent that does report is checked
    here too, because the log line is the only record of which build was connected when — the registry
    forgets it the moment the tunnel drops, deliberately.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    baked_id, baked_token, _k1 = await _tunnel_row("tunnel-build-baked", max_concurrent=2)
    quiet_id, quiet_token, _k2 = await _tunnel_row("tunnel-build-quiet", max_concurrent=2)

    baked = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", baked_token, "model-build-a")
    baked.hello_extra = {
        "agent_version": "0.2.0",
        "agent_build": {"source": "baked", "commit": "1c85d6b", "image_version": "dev-1c85d6b"},
    }
    quiet = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", quiet_token, "model-build-b")
    baked.start()
    quiet.start()

    try:
        with capture_logs() as events:
            await asyncio.wait_for(baked.connected.wait(), timeout=15)
            await asyncio.wait_for(quiet.connected.wait(), timeout=15)

        reported = registry.agent_build(baked_id)
        assert reported is not None and reported.as_log() == "baked:dev-1c85d6b"
        assert reported.version == "0.2.0"
        assert registry.agent_build(quiet_id) is None, (
            "an agent that reported nothing is recorded as having said nothing, not as an unknown build"
        )

        connected = {e["server_id"]: e for e in events if e.get("event") == "tunnel_connected"}
        assert connected[baked_id]["agent_build"] == "baked:dev-1c85d6b", connected[baked_id]
        assert connected[quiet_id]["agent_build"] == "not-reported", connected[quiet_id]
    finally:
        for agent in (baked, quiet):
            if agent.task is not None:
                agent.task.cancel()
        await live_uvicorn.stop(router_server)
        # The endpoint unregisters on disconnect; this is the same cleanup made explicit, because the
        # registry is a process-wide singleton and this suite shares it across tests.
        for sid in (baked_id, quiet_id):
            conn = registry.get(sid)
            if conn is not None:
                registry.unregister(sid, conn)


# --------------------------------------------------------------------------- the answer-side cap (#266)
async def test_frames_beyond_the_answer_buffer_fail_only_that_request() -> None:
    """The registry's own half of #266: one slow client must not become the router's memory.

    A tunneled answer is pushed by the agent at the router's read speed and no faster, so nothing
    pushes back: a client that stops reading leaves every frame the agent sends sitting in this
    process. The receive loop cannot wait for the reader either — it carries every other request
    multiplexed on the connection, which is the mistake #263 and #265 already removed — so the bound
    fails the one request that outgrew it. Asserted here at registry level because that is where the
    memory claim lives: the offending frame is not queued, its request ends with the sentinel, and
    the requests the frame did not touch are untouched.
    """
    cap = 4096
    with _response_cap(cap), capture_logs() as events:
        conn, ws = await _drive([
            {"type": "res", "id": 1, "status": 200,
             "headers": [["content-type", "application/json"]]},
            {"type": "res_data", "id": 1, "data": b64e(b"y" * cap), "fin": False},
            {"type": "res_data", "id": 1, "data": b64e(b"y"), "fin": False},  # one byte past the cap
            {"type": "res_data", "id": 1, "data": b64e(b"and more"), "fin": True},
        ], pendings=2)

    first, second = conn.pending[1], conn.pending[2]
    assert first.overflowed, "the frame that passed the cap must be refused"
    assert isinstance(first.error, AnswerBufferOverflow)
    assert isinstance(first.error, httpx.ReadError), "#264: the tunnel keeps speaking httpx errors"
    assert f"{cap // 1024} KB" in str(first.error), "the refusal names the ceiling it hit"
    assert first.unread_bytes == cap + 1, "the count is of unread bytes, up to and past the cap"
    assert first.data_queue.get_nowait() == b"y" * cap, "bytes already queued are still readable"
    assert first.data_queue.get_nowait() is None, "the refusal ends the body; the rest is dropped"
    assert first.data_queue.empty(), "later frames for a refused answer are not buffered"

    assert second.error is None and not second.overflowed and second.data_queue.empty()
    assert not conn.closed, "an over-cap answer is one request's failure, not the link's"
    assert len(conn.pending) == 2
    assert ws.sent == [{"type": "cancel", "id": 1}], (
        f"the agent must be told to stop producing an answer nobody will read: {ws.sent}")

    named = [e for e in events if e.get("event") == "tunnel_answer_overflow"]
    assert len(named) == 1, [e.get("event") for e in events]
    assert named[0]["limit_bytes"] == cap and named[0]["unread_bytes"] == cap + 1
    assert named[0]["request_id"] == 1 and named[0]["pending"] == 2


async def test_a_relayed_tunnel_stream_is_not_bounded_by_its_total_size() -> None:
    """The bound counts unread bytes, so a generation longer than the cap still streams (#266).

    This is the asymmetry the doc promises: a 40 KB stream relayed against a 2 KB cap is served in
    full, because handing a chunk on gives its bytes back to the count. Were the counter a total of
    what the agent had ever sent, legitimate long generations over a tunnel would break — and the
    streaming doors accumulate nothing, so there would be no memory saved to justify it.
    """
    frames = 20
    ws = _FakeWs([])
    conn = TunnelConnection(ws, server_id=4243)
    with _response_cap(2048):
        pending = conn.new_pending()
        chunks: list[bytes | None] = []
        for i in range(frames):
            assert conn.push_data(pending.id, b"d" * 1024, fin=i == frames - 1) is None
            chunk = await pending.data_queue.get()
            if chunk is not None:
                pending.consume(len(chunk))
            chunks.append(chunk)
            if i == frames - 1:
                chunks.append(await pending.data_queue.get())  # the fin frame's sentinel follows

    assert [c for c in chunks if c is not None] == [b"d" * 1024] * frames
    assert chunks[-1] is None, "the fin frame still ends the body"
    assert not pending.overflowed and pending.error is None
    assert pending.unread_bytes == 0, "consuming hands the buffer back"


async def test_a_tunnel_answer_over_the_response_cap_is_refused_before_it_is_held() -> None:
    """#266's tunnel half in process, and which half of the ticket refused it.

    The refusal the client sees is identical to direct mode — `502 response_too_large`, the same row,
    the slot back, the tunnel still up — which is the point: a caller cannot tell which transport
    refused it. What distinguishes the tunnel here is *where* the refusal happens. Half 1's read would
    catch the size as well, but only after pulling all 4 MB into memory and totalling it, which is the
    +48 MB #106 measured over a tunnel. The registry's per-request bound refuses the frame before any
    of it is queued, so this test asserts the overflow row as well as the answer: without it, the
    router answered correctly and still paid the memory.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, key = await _tunnel_row("tunnel-huge", max_concurrent=1)
    model = f"huge-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    agent.mode = "huge_answer"
    agent.start()

    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)
        with _response_cap(8192), capture_logs() as events:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{router_port}",
                headers={"Authorization": f"Bearer {key}"}, timeout=30.0,
            ) as client:
                refused = await client.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                )
                assert refused.status_code == 502, refused.text
                err = refused.json()["error"]
                assert err["code"] == ANSWER_TOO_LARGE and err["type"] == "upstream_error", err
                assert "8 KB" in err["message"], err

        # Which half of #266 refused it is the point of this test. Half 1's read would have caught the
        # size too, but only after pulling all 4 MB into memory and totalling it; the registry's bound
        # is what refuses the frame before the router holds any of it. Pre-fix this row is absent and
        # the router's RSS is what grew — #106's measured +48 MB over a tunnel.
        named = [e for e in events if e.get("event") == "tunnel_answer_overflow"]
        assert len(named) == 1, [e.get("event") for e in events]
        assert named[0]["limit_bytes"] == 8192
        assert named[0]["unread_bytes"] == 4 * 1024 * 1024, "the whole frame, none of it buffered"

        assert len(agent.cancels) == 1, (
            f"the agent got no abort, so its engine keeps generating an unread answer: {agent.cancels}")
        assert await _active(server_id) == 0, "the refusal must hand the slot back"

        rows = await _rows(model)
        assert [(r.status, r.error_class) for r in rows] == [(502, ANSWER_TOO_LARGE)], rows
        assert rows[0].server_id == server_id, "the server whose answer it was owns the row"

        agent.mode = "ok"
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"}, timeout=30.0,
        ) as client:
            served = await client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            )
        assert served.status_code == 200, f"the tunnel survived the refusal: {served.text}"
        assert registry.is_online(server_id), "one oversized answer is not an outage"
    finally:
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


# --------------------------------------------------------------------------- a caller that hangs up (#322)
async def test_an_abandoned_tunnel_request_tells_its_agent_to_stop() -> None:
    """#322 over a tunnel: closing the router's half of a non-streaming attempt is what carries
    the abort to the agent, and the slot comes back while the agent still holds its own.

    #169 could only abort while queued, so a caller that timed out mid-attempt left the agent's
    engine generating for nobody — #321 measured 900 s of a two-slot machine spent that way. Here
    the agent never answers its chat request (discovery's probes are refused, as in `error` mode)
    and the client's own timeout fires at 0.4 s: the router must
    notice within one `client_disconnect_poll_s`, cancel the pending tunnel request (the agent
    reads that as its `cancel` frame), and free the single slot inside a poll rather than at the
    transport's 30 s head timeout.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, key = await _tunnel_row("tunnel-abandon", max_concurrent=1)
    model = f"abandon-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    agent.mode = "hold"
    agent.start()

    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"}, timeout=0.4,
        ) as client:
            with pytest.raises(httpx.TimeoutException):
                await client.post(
                    "/v1/chat/completions",
                    json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                )
        # Measured from the moment the client is gone: 40 waits of 0.05 s is 2 s, against the 30 s
        # the transport would otherwise wait for a head. Without #322 the slot stays held for that
        # whole window, which is #321's ghost work.
        for _ in range(40):
            if await _active(server_id) == 0:
                break
            await asyncio.sleep(0.05)
        assert await _active(server_id) == 0, "the abandoned attempt kept the only slot"

        assert agent.held is not None, "the agent never saw the chat request"
        assert agent.cancels.count(agent.held) == 1, (
            f"the router never told its agent to stop the held request: {agent.cancels}")

        rows = await _rows(model)
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [
            (499, CLIENT_CANCELLED, server_id)], rows
        assert rows[0].latency_ms is not None and rows[0].latency_ms < 3_000, rows[0].latency_ms
        assert registry.is_online(server_id), "a caller leaving is not an outage on the tunnel"
    finally:
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


# --------------------------------------------------------------------------- a wait that ran out (#432)
async def test_a_head_that_never_arrives_is_recorded_without_blaming_the_machine() -> None:
    """#432's ruling on a live tunnel: the wait is in the ledger, and the machine is not charged for it.

    `hold` is exactly the shape the window exists for. An engine that answers a non-streaming request in
    one piece sends nothing at all — not its status line — until the whole completion exists, so a long
    answer is silent for as long as the answer takes. Before this ticket that silence was recorded as
    `transport_error`, which entered the server's rolling outcome window and therefore its error rate and
    routing score, and answered the caller `502 upstream_error` quoting a transport exception that named
    an internal server id. Both halves change here, and neither is a dropped record: the row is still
    written, status 0 with its own class, so the errors-by-class view and the Requests page still show
    that a wait happened.

    The window is set to 0.5 s so the rig pays half a second instead of five minutes — and that number is
    what the caller is told back, which is the reason the exception carries it: the answer has to quote
    the window the request was held to, not whatever the setting says later.
    """
    settings = get_settings()
    original = settings.tunnel_head_timeout_s
    settings.tunnel_head_timeout_s = 0.5
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, key = await _tunnel_row("tunnel-patience", max_concurrent=2)
    model = f"patience-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    agent.mode = "hold"
    agent.start()

    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)
        body = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"}, timeout=20.0,
        ) as client:
            plain = await client.post("/v1/chat/completions", json=body)
            assert plain.status_code == 504, plain.text
            err = plain.json()["error"]
            assert (err["type"], err["code"]) == ("server_error", UPSTREAM_TIMEOUT), err
            assert "0.5 seconds" in err["message"], err["message"]
            assert "streamed" in err["message"], (
                "a non-streamed request was refused without the one remedy that fits it: " + err["message"])
            assert f"server {server_id}" not in err["message"], (
                f"the refusal still names a machine the caller cannot see: {err['message']}")

            streamed = await client.post("/v1/chat/completions", json={**body, "stream": True})
            assert streamed.status_code == 504, streamed.text
            s_err = streamed.json()["error"]
            assert (s_err["type"], s_err["code"]) == ("server_error", UPSTREAM_TIMEOUT), s_err
            assert "sent any data" in s_err["message"], s_err["message"]
            assert "stream" not in s_err["message"], (
                f"the streamed request was told to stream, which is what it asked for: {s_err['message']}")

        # Two attempts, both the router's own window: written with their own class, on the machine they
        # were asked of. Status 0 because no engine answered — the same code a transport failure uses,
        # so the ledger keeps the difference in the class rather than by hiding the row.
        rows = await _rows(model)
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [
            (0, UPSTREAM_TIMEOUT, server_id), (0, UPSTREAM_TIMEOUT, server_id)], rows
        assert all(r.latency_ms is not None and r.latency_ms >= 400 for r in rows), \
            [r.latency_ms for r in rows]

        # The machine's figures did not move. `window_counts()` is the (ok, bad) pair `error_rate_1h` is a
        # ratio of, and that rate is what the routing score is discounted by: #432's rule is that a window
        # expiring on an engine still composing its answer enters neither.
        runtime = metrics_registry.peek(server_id)
        counts = runtime.window_counts() if runtime is not None else (0, 0)
        assert counts[1] == 0, f"the wait was charged to the machine: window_counts()={counts}"
        assert runtime is None or runtime.error_rate_1h() == 0.0, runtime.error_rate_1h()
        assert registry.is_online(server_id), "an engine that had not answered yet took its tunnel down"
        assert await _active(server_id) == 0, "the window is being paid for with a held slot"
        # Discovery's refused probes produce cancels of their own, so the assertion is about the two
        # requests this agent actually held: each one was aborted, not left generating for nobody.
        assert len(agent.holds) == 2, agent.holds
        assert all(rid in agent.cancels for rid in agent.holds), (
            f"the router never told its agent to stop its two held requests: {agent.cancels}")
    finally:
        settings.tunnel_head_timeout_s = original
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


# --------------------------------------------------------------------------- the same wait, on a realtime turn (#615)
async def test_a_realtime_turn_that_waited_out_charges_nothing_to_the_machine() -> None:
    """#432's ruling reaches the realtime walk of the same candidates, on a tunnel.

    #432 landed in the HTTP dispatch arm, and a realtime turn walks the same candidates over the same
    transport — `build_client` on a tunnel server is `TunnelTransport`, so its head expires the same way
    and raises the same named type. Before this ticket the arm treated every transport failure as one
    fact: the turn was recorded `transport_error` with the machine charged — into its error rate, its
    routing score and the fault columns — and the socket received an interpolated 502 naming an internal
    server id, the leak #432 closed on the HTTP surface and #206 ruled out in general.

    A realtime turn always streams, so the window can mean one thing here: the engine took the turn and
    sent nothing. That is the streamed wording, and it is the only one this surface can honestly use. The
    session is asserted to survive both refusals, because a turn that fails before its first delta ends
    with an `error` event and the socket goes on serving turns — a refusal that closed the session would
    be an outage the router invented.
    """
    settings = get_settings()
    original = settings.tunnel_head_timeout_s
    settings.tunnel_head_timeout_s = 0.5
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, key = await _tunnel_row("tunnel-rt-patience", max_concurrent=1)
    model = f"rt-patience-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    agent.mode = "hold"
    agent.start()

    async def _turn(ws) -> list[dict]:
        await ws.send(json.dumps({"type": "response.create", "input": "hi"}))
        events: list[dict] = []
        async with asyncio.timeout(20):
            while True:
                ev = json.loads(await ws.recv())
                events.append(ev)
                if ev.get("type") == "error":
                    return events

    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)
        async with connect(
            f"ws://127.0.0.1:{router_port}/v1/realtime?model={model}",
            additional_headers={"Authorization": f"Bearer {key}"}, close_timeout=3,
        ) as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            assert hello["type"] == "session.created", hello

            for turn in (1, 2):
                events = await _turn(ws)
                err = events[-1]["error"]
                assert (err["type"], err["code"]) == ("server_error", UPSTREAM_TIMEOUT), err
                assert "0.5 seconds" in err["message"], err["message"]
                # The head of a streamed request rides with its first token, so silence here is not a
                # slow composer: it is an engine that accepted the turn and produced nothing — and it is
                # never the "retry as a streamed request" remedy the non-streamed refusal offers.
                assert "sent any data" in err["message"], err["message"]
                assert "streamed request" not in err["message"], err["message"]
                assert f"server {server_id}" not in err["message"], (
                    f"the turn's refusal still names a machine the client cannot see: {err['message']}")
                assert not [e for e in events if e.get("type") == "response.created"], (
                    f"turn {turn} announced a response no engine began: {events}")

        # Two turns, both ended by the router's own window, each written with its own class on the
        # machine it was asked of — and neither one a fault of that machine.
        rows = await _rows(model)
        assert [(r.status, r.error_class, r.server_id) for r in rows] == [
            (0, UPSTREAM_TIMEOUT, server_id), (0, UPSTREAM_TIMEOUT, server_id)], rows
        assert all(r.latency_ms is not None and r.latency_ms >= 400 for r in rows), \
            [r.latency_ms for r in rows]
        runtime = metrics_registry.peek(server_id)
        counts = runtime.window_counts() if runtime is not None else (0, 0)
        assert counts[1] == 0, f"the wait was charged to the machine: window_counts()={counts}"
        assert runtime is None or runtime.error_rate_1h() == 0.0, runtime.error_rate_1h()
        assert registry.is_online(server_id), "a turn that waited out took its tunnel down"

        for _ in range(40):
            if await _active(server_id) == 0:
                break
            await asyncio.sleep(0.05)
        assert await _active(server_id) == 0, "the refused turns kept the only slot"
        assert len(agent.holds) == 2, agent.holds
        assert all(rid in agent.cancels for rid in agent.holds), (
            f"the router left both held turns generating for nobody: {agent.cancels}")
    finally:
        settings.tunnel_head_timeout_s = original
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


# --------------------------------------------------------------------------- one connection per server (#692)
async def test_a_second_connection_with_the_same_token_replaces_the_first() -> None:
    """#692's ruling (option A, 2026-12-13): latest-wins, and the replaced connection's work fails.

    Two tunnels present the same token — an agent restarting, or a second container wrongly sharing
    one token. The token identifies **one** server slot, so the registry holds one connection per
    server row and the **newer** connection takes it: `register` marks the older one closed, fails
    its pending requests with "replaced by a newer connection", and closes its socket with code 1000.
    The second connection is not refused — option B was rejected, because refusing a duplicate until
    the old connection times out turns every legitimate reconnect into a wait — and the two do not
    fight for residency. What the ruling accepts: two *different* machines sharing one token is a
    config error, and the older machine's in-flight work fails as a result; the operator fixes it at
    the source, one token per machine.
    """
    old_ws = _FakeWs([])
    old = TunnelConnection(old_ws, server_id=4242)
    pending = old.new_pending()
    await registry.register(old)

    new_ws = _FakeWs([])
    new = TunnelConnection(new_ws, server_id=4242)
    await registry.register(new)

    try:
        assert registry.get(4242) is new, "the newer connection did not take the slot"
        assert old.closed, "the replaced connection was not marked closed"
        assert old_ws.close_calls == [(1000, "replaced by a newer connection")], old_ws.close_calls
        assert isinstance(pending.error, ConnectionError), pending.error
        assert "replaced by a newer connection" in str(pending.error), pending.error
        assert pending.head.done() and pending.head.exception() is pending.error, (
            "the replaced connection's in-flight request did not fail on its head future")
    finally:
        registry.unregister(4242, new)


async def test_a_tunnel_frame_carries_no_caller_cookie() -> None:
    """#950: an agent is somebody else's process, so what a frame carries is a disclosure.

    The direct hop has its own assertion (`tests/test_api_surface.py`); this is the tunnel's half, read
    from the agent's side of the wire rather than from the router's dict. A `Cookie:` here is one line
    away from a third-party engine, and the cookie most likely to be in it is `lr_session` — set with
    `path="/"`, so a browser signed into the panel sends it on same-origin `/v1` traffic too. An
    ordinary caller header is asserted beside it, because a filter that dropped everything would pass
    a check written only for the leak.
    """
    router_server = await _start(router_app)
    router_port = router_server.port
    server_id, token, key = await _tunnel_row("tunnel-no-cookie", max_concurrent=2)
    model = f"nocookie-{server_id}"
    agent = _FakeAgent(f"ws://127.0.0.1:{router_port}/tunnel", token, model)
    agent.start()
    try:
        await asyncio.wait_for(agent.connected.wait(), timeout=15)
        await _wait_online(server_id, model)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{router_port}",
            headers={"Authorization": f"Bearer {key}"}, timeout=30.0,
        ) as client:
            r = await client.post(
                "/v1/chat/completions",
                json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
                headers={"cookie": "lr_session=forged-by-the-browser", "x-caller-tag": "keep-me"},
            )
            assert r.status_code == 200, r.text
        chat = [m for m in agent.requests
                if str(m.get("path", "")).startswith("/v1/chat/completions")]
        assert chat, f"the agent never saw the chat request: {[m.get('path') for m in agent.requests]}"
        names = {str(h[0]).lower() for h in chat[-1]["headers"]}
        assert "cookie" not in names, f"the caller's cookie crossed the tunnel: {chat[-1]['headers']}"
        assert "authorization" not in names, "the caller's client key stays off the engine hop (#163)"
        assert "x-caller-tag" in names, "an ordinary caller header still relays"
        assert "content-type" in names, "the body's own type relays"
    finally:
        if agent.task is not None:
            agent.task.cancel()
        await live_uvicorn.stop(router_server)


def test_both_ends_of_the_tunnel_drop_the_same_credential() -> None:
    """The rule is not one door's private behaviour (#950).

    The router filters the frame it writes, and the agent filters what it hands its local engine. A
    change to either set alone would leave the other still carrying a session credential, and neither
    end runs the other's code, so the two names are asserted together rather than trusted to match.
    `HOP_BY_HOP` is asserted *without* the cookie on purpose: a cookie is not a hop-by-hop header, and
    folding it in there would make that set describe something it is not.
    """
    assert "cookie" in CROSS_TUNNEL_DROP and "cookie" in DROP_TO_ENGINE
    assert "cookie" not in HOP_BY_HOP
    assert CROSS_TUNNEL_DROP >= HOP_BY_HOP, "the tunnel still drops what is hop-by-hop"
