"""#960 (agent side): three doors the tunnel agent itself is missing.

The agent runs on somebody else's inference host and reads a wire the router writes — but the router is
not the only thing that can write that wire, and the review measured three places where the agent trusts
what arrives without asking a question about it.

1. **A frame can name any URL, not only its engine.** `connect_and_run` builds
   `httpx.AsyncClient(base_url=engine_url)`, and httpx lets an absolute URL *replace* that base. A frame
   naming `http://169.254.169.254/latest/meta-data/` is therefore dialled instead of the operator's
   engine, which makes the agent an SSRF proxy on the host it runs on. The router sends only engine API
   paths today; that is a fact about one implementation, not a contract. Same class as #950's cookie gate
   in this file: the agent is the second gate, not the only one.
2. **A malformed `req` frame raises, and an exception kills every other request.** `msg["method"]` and
   `msg["path"]` were read unguarded, so a frame missing either raised inside `_serve`'s receive loop: the
   multiplexed connection ends, and with it every other request riding on that tunnel. The router's own
   loop refuses a bad frame and stays up (#265); the agent's loop did not answer at all.
3. **An answer chunk can be bigger than the frame cap.** Request bodies are framed in 4 MiB pieces
   (`tunnel.protocol.MAX_BODY_CHUNK_BYTES`) so base64 plus JSON stays under `MAX_MESSAGE_BYTES` = 16 MiB.
   The answer side had no equivalent: `aiter_bytes()` yields whatever the engine handed over, and one
   9 MiB chunk becomes ~12 MiB of base64 inside a JSON frame. The failure is not one request — the frame
   is refused, the socket dies, and everything multiplexed on it fails.
4. **A handshake refused at HTTP level exits the process.** The reconnect loop caught
   `ConnectionClosed` and `OSError` only. `websockets.InvalidStatus` — what a 403 for a rotated or revoked
   token raises — escaped it, so the agent exited and `--restart unless-stopped` began restarting it every
   few seconds against a router that keeps refusing, on a machine nobody is watching, with a log line that
   says nothing about the token.

The same rule then reaches the two places in this loop that still trusted the peer: `json.loads` and the
`req_data` id (both could raise, which is #265's cost on the agent's side), and the request body it
accumulates — `buf["body"] +=` grew for as long as the peer kept sending frames, with no ceiling at all.
Reviewing that commit found the two gaps still in the same loop, and they are the last section here: the
ceiling counted `buffers` while `fin` moves a request into `tasks` (so an engine that never answered let a
peer open work for free), and only `req_data` asked about its id — `req` indexes `buffers` with whatever
arrived, which raises on `[]`, and `cancel` looked one up unchecked.

What is *not* here: the container's `--network host`, the token's placement in the command, the `ws://`
default, and image pinning. Those change the command every operator pastes and are #1039. The router-side
frame validation, tunnel-mode `engine_url` validation and the replaced-connection teardown race have since
landed on #960; the `/tunnel` pre-`hello` bound is the last finding and is tracked as its own question.
"""
from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest
import websockets
from structlog.testing import capture_logs

from buncha_ai_tunnel import client as agent
from buncha_ai_tunnel.client import (
    ENGINE_METHODS,
    MAX_BODY_CHUNK_BYTES,
    RETRYABLE_CONNECTION_ERRORS,
    _proxy,
    _serve,
    engine_request_path,
    handshake_refusal,
)

ABSOLUTE = "http://169.254.169.254/latest/meta-data/"
GOOD_PATH = "/v1/chat/completions"


class _FakeWS:
    """The two methods the agent uses on its socket, with the frames it sent kept parsed.

    Not a real WebSocket: everything under test is a decision about a frame, and the socket is the thing
    that must not be in the way.
    """

    def __init__(self, incoming: list[dict | str], *, hold: bool = False) -> None:
        # Kept as the test wrote it, so a case can still reach in and pop a key. A str is handed to the
        # loop as it arrived (see `__aiter__`), which is how a frame that is not JSON is testable.
        # `hold` keeps the socket open after the frames run out: `_serve` cancels whatever is still in
        # flight when its socket ends, so a case that needs the engine to have been dialled cannot let
        # the loop reach that line.
        self._incoming = list(incoming)
        self.hold = hold
        self.sent: list[dict] = []

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))

    def __aiter__(self):
        async def _read():
            for frame in self._incoming:
                yield frame if isinstance(frame, str) else json.dumps(frame)
            if self.hold:
                await asyncio.Event().wait()

        return _read()


def _engine(body: bytes | dict | None = None) -> tuple[httpx.AsyncClient, list[str]]:
    """An engine client whose base is this test's host, and the URLs it was actually asked for."""
    dials: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        dials.append(f"{request.method} {request.url}")
        if isinstance(body, dict):
            return httpx.Response(200, json=body)
        if body is not None:
            return httpx.Response(200, content=body)
        return httpx.Response(200, json={"ok": True})

    return httpx.AsyncClient(base_url="http://engine.test", transport=httpx.MockTransport(handler)), dials


def _req(rid: int = 1, method: str = "POST", path: str = GOOD_PATH, **omit) -> dict:
    frame: dict = {"type": "req", "id": rid, "method": method, "path": path, "headers": []}
    for key in omit:
        frame.pop(key, None)
    return frame


# ------------------------------------------------------------------ 1 and 2: what a frame may name
@pytest.mark.parametrize("path", [
    ABSOLUTE,
    "https://attacker.example/v1",
    "//attacker.example/v1",
    "v1/models",
    "",
    "/v1/models\n",
    "/v1/" + "x" * 3000,
])
def test_a_path_that_is_not_a_relative_engine_path_is_refused(path: str) -> None:
    """The engine's base URL is the operator's machine; a frame must not be able to replace it."""
    engine, dials = _engine()
    ws = _FakeWS([_req(path=path), {"type": "req_data", "id": 1, "data": "", "fin": True}])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    assert dials == [], f"the agent dialled the frame's address: {dials}"
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["bad_request_frame"], ws.sent


def test_a_frame_that_is_missing_method_or_path_is_answered_not_raised() -> None:
    """A `KeyError` inside the receive loop ends the tunnel, so it costs every other request (#960).

    Before the guard this raised and the exception propagated out of `_serve`, which is the failure the
    router's own loop already refuses to have (#265).
    """
    engine, dials = _engine()
    ws = _FakeWS([_req(method=None), _req(path=None), {"type": "ping", "ts": 1}])
    ws._incoming[0].pop("method")
    ws._incoming[1].pop("path")

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())  # must not raise
    assert len([f for f in ws.sent if f["type"] == "error"]) == 2, ws.sent
    assert dials == []


@pytest.mark.parametrize("method", ["TRACE", "CONNECT", "post ", "", None])
def test_a_method_the_engine_cannot_be_asked_with_is_refused(method: str | None) -> None:
    """The verb set is closed rather than echoed: `CONNECT` asks the client to open a tunnel."""
    engine, dials = _engine()
    frame = _req(method="post " if method == "post " else method)
    if method is None:
        frame.pop("method")
    ws = _FakeWS([frame, {"type": "req_data", "id": 1, "data": "", "fin": True}])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    assert dials == [], f"dialled with {method!r}"
    assert any(f["type"] == "error" for f in ws.sent), ws.sent


def test_an_ordinary_request_is_still_proxied_to_the_engine() -> None:
    """The control, so the refusals above are not vacuous: a real frame reaches the engine.

    Driven through `_proxy` rather than the receive loop, because `_serve` cancels whatever is still
    in flight when its socket ends, and this assertion needs the request to have finished.
    """
    engine, dials = _engine({"ok": True})
    ws = _FakeWS([])

    async def go() -> None:
        await _proxy(ws, engine, 1, "POST", GOOD_PATH, [], b"hi", agent.get_logger("test"))

    asyncio.run(go())
    assert dials == [f"POST http://engine.test{GOOD_PATH}"], dials
    assert ws.sent[0]["type"] == "res" and ws.sent[0]["status"] == 200, ws.sent
    assert ws.sent[-1] == {"type": "res_data", "id": 1, "data": "", "fin": True}
    body = b"".join(base64.b64decode(f["data"]) for f in ws.sent if f["type"] == "res_data")
    assert json.loads(body) == {"ok": True}


def test_the_proxy_itself_refuses_an_address_it_was_not_given() -> None:
    """`_serve` checks first, and `_proxy` checks again: it is the door that actually dials (#960).

    Called directly rather than through the receive loop, because the guard has to hold for whoever
    calls `_proxy`, not only for the one caller that exists today.
    """
    engine, dials = _engine()
    ws = _FakeWS([])

    async def go() -> None:
        await _proxy(ws, engine, 7, "GET", ABSOLUTE, [], b"", agent.get_logger("test"))

    asyncio.run(go())
    assert dials == [], f"_proxy dialled the frame's address: {dials}"
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["bad_request_frame"], ws.sent


def test_the_verb_set_excludes_the_verbs_that_ask_for_a_tunnel() -> None:
    """Echoing the caller's method would let `CONNECT` open a tunnel through the engine."""
    assert "CONNECT" not in ENGINE_METHODS
    assert "TRACE" not in ENGINE_METHODS
    assert {"GET", "POST"} <= ENGINE_METHODS


def test_the_path_rule_is_about_url_parts_not_a_prefix() -> None:
    """`urlsplit`, not `startswith("/")`: an authority and credentials have to be seen, not assumed away."""
    assert engine_request_path(GOOD_PATH) == GOOD_PATH
    assert engine_request_path("/v1/models?ctx=1") == "/v1/models?ctx=1"
    assert engine_request_path(ABSOLUTE) is None
    assert engine_request_path("//host/x") is None
    assert engine_request_path("http://user:pass@host/x") is None


# ------------------------------------------------------------------ 3: the size of an answer frame
def test_an_answer_is_split_into_frames_the_connection_can_carry() -> None:
    """One oversized chunk is not one failed request: the frame is refused and the socket dies (#960)."""
    payload = b"z" * (MAX_BODY_CHUNK_BYTES * 2 + 17)
    engine, dials = _engine(payload)
    ws = _FakeWS([])

    async def go() -> None:
        await _proxy(ws, engine, 1, "POST", GOOD_PATH, [], b"", agent.get_logger("test"))

    asyncio.run(go())
    assert dials == [f"POST http://engine.test{GOOD_PATH}"]
    data_frames = [f for f in ws.sent if f["type"] == "res_data" and f["data"]]
    sizes = [len(base64.b64decode(f["data"])) for f in data_frames]
    assert sum(sizes) == len(payload), "the answer did not reassemble"
    assert all(size <= MAX_BODY_CHUNK_BYTES for size in sizes), (
        f"an answer frame carried {max(sizes)} raw bytes; base64 plus JSON is over the 16 MiB cap "
        f"above {MAX_BODY_CHUNK_BYTES}"
    )
    assert len(data_frames) == 3, f"expected three chunks, got {sizes}"
    assert ws.sent[-1] == {"type": "res_data", "id": 1, "data": "", "fin": True}, ws.sent[-1]


def test_the_agent_and_the_router_agree_on_the_chunk_size() -> None:
    """This package ships without the router, so the agreement is stated in both places (#960)."""
    from buncha_ai.tunnel.protocol import MAX_BODY_CHUNK_BYTES as ROUTER_CHUNK

    assert ROUTER_CHUNK == MAX_BODY_CHUNK_BYTES


def _streaming_engine(chunk: bytes, repeats: int, hold_after: float) -> httpx.AsyncClient:
    """An engine that answers an SSE body piece by piece, then keeps the response open.

    The hold is the point: an answer whose frames only appear after the engine closes cannot be told
    apart from one that was forwarded live unless the response is still open while they arrive.
    """
    async def body():
        for _ in range(repeats):
            yield chunk
            await asyncio.sleep(0.02)
        await asyncio.sleep(hold_after)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body(), headers={"content-type": "text/event-stream"})

    return httpx.AsyncClient(base_url="http://engine.test", transport=httpx.MockTransport(handler))


def test_a_streamed_answer_is_forwarded_as_the_engine_produces_it() -> None:
    """The frame ceiling must not become a buffer the answer waits to fill (#1157).

    `aiter_bytes(MAX_BODY_CHUNK_BYTES)` yields when the size fills, so an answer under 4 MiB — every
    chat completion — left the agent only when the engine closed the response. Measured on Elena: a
    300-token streamed answer on `inwin-fusion` arrived as five frames inside 10 ms at 7.08 s, and the
    same probe on a server whose agent was still on the older image arrived as 43 frames spread over
    11.7 s. The cost is not only latency: the silence past the proxy's 15 s keep-alive interval is what
    made it write a `: keep-alive`, and the frame boundary left a partial `data:` line for that comment
    to split (#1154).

    Driven through `_proxy` with the response still open, because the assertion needs the frames to have
    arrived *before* the engine finishes.
    """
    engine = _streaming_engine(b"data: " + b"x" * 40 + b"\n\n", repeats=3, hold_after=5.0)
    ws = _FakeWS([])

    async def go() -> tuple[int, bool]:
        task = asyncio.create_task(
            _proxy(ws, engine, 1, "POST", GOOD_PATH, [], b"", agent.get_logger("test"))
        )
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while asyncio.get_running_loop().time() < deadline:
                if len([f for f in ws.sent if f["type"] == "res_data" and f["data"]]) >= 3:
                    break
                await asyncio.sleep(0.01)
            forwarded = len([f for f in ws.sent if f["type"] == "res_data" and f["data"]])
            still_open = not task.done()
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return forwarded, still_open

    forwarded, still_open = asyncio.run(go())
    assert forwarded >= 3, (
        f"only {forwarded} frame(s) left the agent while the engine was still answering: the answer "
        "is being buffered to the frame size instead of capped at it"
    )
    assert still_open, "the agent forwarded only when the engine closed the response"
    body = b"".join(base64.b64decode(f["data"]) for f in ws.sent if f["type"] == "res_data")
    assert body.count(b"\n\n") >= 3, f"the frames did not carry the SSE events: {body!r}"


# ------------------------------------------------------------------ 4: what a refused handshake does
class _HandshakeResponse:
    """The one attribute websockets reads off a rejected upgrade (`http11.Response.status_code`)."""

    def __init__(self, status: int) -> None:
        self.status_code = status


def _invalid_status(status: int) -> websockets.InvalidStatus:
    return websockets.exceptions.InvalidStatus(_HandshakeResponse(status))


def test_a_handshake_refusal_is_retryable_and_names_its_status() -> None:
    """`InvalidStatus` was outside the caught tuple, so a revoked token exited the agent (#960)."""
    for status in (400, 401, 403, 404, 500):
        exc = _invalid_status(status)
        assert isinstance(exc, RETRYABLE_CONNECTION_ERRORS), (
            f"HTTP {status} escaped the reconnect loop, which ends the process"
        )
        assert handshake_refusal(exc) == status


def test_a_dropped_socket_is_still_a_dropped_socket() -> None:
    """The two log lines stay apart: a token problem must not read as a network failure, and the other
    way round is just as bad — an operator who sees `handshake_refused` looks for a token.

    Subclass relations rather than constructed sockets: `ConnectionClosed` is inside `WebSocketException`,
    so the widened tuple still catches everything the old one did.
    """
    assert issubclass(websockets.ConnectionClosed, RETRYABLE_CONNECTION_ERRORS)
    assert issubclass(websockets.ConnectionClosedOK, RETRYABLE_CONNECTION_ERRORS)
    assert issubclass(OSError, RETRYABLE_CONNECTION_ERRORS)
    assert handshake_refusal(websockets.WebSocketException("link dropped")) is None
    assert handshake_refusal(OSError("connection refused")) is None


@pytest.mark.slow
def test_the_agent_backs_off_instead_of_exiting(monkeypatch) -> None:
    """The restart-loop shape, measured: two refused handshakes and the process is still in its loop.

    Long set (#737): the loop's own backoff is 1 s then 2 s, so this waits on the real timer rather than
    a fake clock the loop does not use.
    """
    attempts: list[int] = []

    class _Refusing:
        async def __aenter__(self):
            raise _invalid_status(403)

        async def __aexit__(self, *args):
            return False

    def connect(*args, **kwargs):
        attempts.append(1)
        return _Refusing()

    monkeypatch.setattr(agent.websockets, "connect", connect)
    monkeypatch.setattr(agent.random, "uniform", lambda _a, _b: 0.0)

    async def go() -> None:
        task = asyncio.create_task(
            agent.connect_and_run("ws://router.test/tunnel", "tok", "http://engine.test")
        )
        with capture_logs() as logs:
            await asyncio.sleep(3.2)
            still_running = not task.done()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        return len(attempts), still_running, [dict(line) for line in logs]

    attempts_made, still_running, events = asyncio.run(go())
    assert attempts_made >= 2, "the agent exited after the first refusal"
    assert still_running, "the loop ended rather than backing off"
    assert "handshake_refused" in [line["event"] for line in events], events
    refused = [line for line in events if line["event"] == "handshake_refused"]
    assert refused[0]["status"] == 403, refused[0]
    assert refused[0]["token_may_need_regenerating"] is True, refused[0]


# --------------------------------------------------------------------------- the loop's own guard (#960)
def test_a_frame_that_is_not_json_is_answered_and_the_loop_carries_on() -> None:
    """Text that is not JSON used to fault the loop, costing every other request (#960).

    One frame in, one refusal out, and the request that follows it is still served — which is the part
    worth pinning: a guard that answers but leaves the loop dead is no better than the raise. The loop
    is cancelled rather than left to drain, because `_serve` cancels what is still in flight when its
    socket ends, and the assertion needs the dial to have happened.
    """
    engine, dials = _engine({"ok": True})
    ws = _FakeWS(["hello there", _req(), {"type": "req_data", "id": 1, "data": "aGk=", "fin": True}],
                 hold=True)

    async def go() -> None:
        task = asyncio.create_task(_serve(ws, engine, agent.get_logger("test")))
        for _ in range(100):
            if dials:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())  # must not raise
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["bad_frame"], ws.sent
    assert dials == [f"POST http://engine.test{GOOD_PATH}"], dials


def test_a_frame_that_is_json_but_not_an_object_is_answered() -> None:
    """`[1,2,3]` parses and then faults on `.get` — the other half of the same raise (#960)."""
    engine, dials = _engine()
    ws = _FakeWS(["[1,2,3]", '{"type": "ping", "ts": 1}'])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["bad_frame"], ws.sent
    assert dials == []


def test_a_req_data_frame_without_an_id_is_answered_not_keyerrored() -> None:
    """`msg["id"]` on a frame that carries none was a KeyError inside the loop (#960)."""
    engine, dials = _engine()
    ws = _FakeWS([{"type": "req_data", "data": "", "fin": True}])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["bad_frame"], ws.sent
    assert ws.sent[0]["id"] is None, ws.sent[0]
    assert dials == []


def test_a_req_data_payload_that_is_not_base64_is_answered() -> None:
    """`b64decode` faults on a short payload, and that raise is the same fault as the others (#960)."""
    engine, dials = _engine()
    ws = _FakeWS([_req(), {"type": "req_data", "id": 1, "data": "a", "fin": True}])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["bad_frame"], ws.sent
    assert dials == [], "a half-decoded body was still sent to the engine"


def test_a_frame_naming_a_request_this_agent_never_opened_is_ignored() -> None:
    """The router's rule for an unattributed frame, mirrored: log it, answer nothing, stay up.

    A refusal here would answer a frame the agent cannot correlate with any work, and the peer has
    nothing to act on.
    """
    engine, dials = _engine()
    ws = _FakeWS([{"type": "req_data", "id": 999, "data": "aGk=", "fin": True}])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    with capture_logs() as logs:
        asyncio.run(go())
    assert ws.sent == [], f"an unattributed frame drew a reply: {ws.sent}"
    assert [e["event"] for e in logs] == ["frame_unattributed"], logs
    assert dials == []


def test_a_body_bigger_than_the_agent_will_hold_is_refused_and_dropped(monkeypatch) -> None:
    """`buf["body"] +=` had no ceiling: frames alone could empty the inference host's RAM (#960).

    The request is dropped rather than truncated. An engine handed half a body would answer something
    nobody asked for, and its `fin` after the refusal must not resurrect it.
    """
    monkeypatch.setattr(agent, "MAX_REQUEST_BODY_BYTES", 64)
    engine, dials = _engine()
    big = base64.b64encode(b"x" * 48).decode()
    ws = _FakeWS([
        _req(),
        {"type": "req_data", "id": 1, "data": big, "fin": False},
        {"type": "req_data", "id": 1, "data": big, "fin": False},
        {"type": "req_data", "id": 1, "data": "", "fin": True},
    ])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["body_too_large"], ws.sent
    assert dials == [], "an over-cap request still reached the engine"


def test_the_agent_refuses_to_open_more_requests_than_it_will_hold(monkeypatch) -> None:
    """A peer that opens request ids forever holds one buffer each (#960).

    Legitimate concurrency is bounded by the router's slots for this row, so this ceiling is the guard
    against a taken-over router rather than a limit anyone serving real traffic reaches.
    """
    monkeypatch.setattr(agent, "MAX_OPEN_REQUESTS", 2)
    engine, dials = _engine()
    frames = [_req(rid=i) for i in (1, 2, 3, 4)]
    ws = _FakeWS(frames)

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["too_many_requests"] * 2, ws.sent
    assert dials == []


# ------------------------------------------------- the ceiling's other half, and the ids it indexes by
def _silent_engine() -> tuple[httpx.AsyncClient, list[str]]:
    """An engine that takes the request and never answers: a hung generation, or one that is merely slow.

    Needed because the ceiling is about work that is *held*, and an in-flight request is held by its
    task rather than by a buffer.
    """
    dials: list[str] = []
    never = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        dials.append(f"{request.method} {request.url}")
        await never.wait()
        raise AssertionError("unreachable while the test's socket is open")

    return httpx.AsyncClient(base_url="http://engine.test", transport=httpx.MockTransport(handler)), dials


def test_work_that_is_answering_still_counts_against_the_ceiling(monkeypatch) -> None:
    """`req` then `fin` moves a request out of `buffers` and into `tasks`, and only one dict was counted.

    With the ceiling on `buffers` alone, a peer whose engine never answers opened in-flight work forever
    without ever tripping the guard — and an in-flight request is not free: it holds the request body,
    the engine connection, and whatever of the answer has been read. This is the ceiling the guard
    intended, applied to the work rather than to one dict's length.
    """
    monkeypatch.setattr(agent, "MAX_OPEN_REQUESTS", 2)
    engine, dials = _silent_engine()
    frames: list[dict] = []
    for rid in (1, 2, 3, 4):
        frames.append(_req(rid=rid))
        frames.append({"type": "req_data", "id": rid, "data": "", "fin": True})
    ws = _FakeWS(frames)

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    # ids 1 and 2 became in-flight work, so 3 and 4 are refused rather than added to the pile.
    errors = [f for f in ws.sent if f["type"] == "error"]
    assert [f["code"] for f in errors] == ["too_many_requests"] * 2, ws.sent
    assert [f["id"] for f in errors] == [3, 4], ws.sent
    assert len(dials) <= 2, f"the ceiling let {len(dials)} requests reach the engine"


# ---------------------------------------------------------------- a request id is used once per request
def test_a_second_req_for_an_id_that_is_still_open_is_refused() -> None:
    """A repeated `req` id was a second request wearing the first one's name (#960's second review).

    The id is a per-connection number the router takes from a counter and never reuses while a request is
    open, so a second `req` for the same id is not a retry: it is either a bug or a peer probing the
    agent's bookkeeping. Accepting it put a fresh buffer under an id whose task was still running, and
    the next `fin` overwrote `tasks[rid]` — the first proxy task carried on with nothing pointing at it,
    and when it finished its own done-callback popped the *newer* task out of `tasks`. What is not in
    `tasks` is not counted by the ceiling and not reachable by `cancel`, so the peer had bought work the
    agent could neither bound nor stop.
    """
    engine, _ = _silent_engine()
    frames = [
        _req(rid=1),
        {"type": "req_data", "id": 1, "data": "", "fin": True},
        _req(rid=1),  # id 1 is still answering
        {"type": "req_data", "id": 1, "data": "", "fin": True},
    ]
    ws = _FakeWS(frames)

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    errors = [f for f in ws.sent if f["type"] == "error"]
    assert [(f["code"], f["id"]) for f in errors] == [("bad_request_frame", 1)], ws.sent


def test_a_second_req_for_an_id_that_is_still_buffering_is_refused() -> None:
    """The same rule one frame earlier: an id with a half-received body is still an open request.

    Overwriting `buffers[rid]` reset the body counter, so `MAX_REQUEST_BODY_BYTES` restarted for that id
    and a peer could stream an unlimited body through one id by re-opening it whenever it neared the cap.
    """
    engine, _ = _engine()
    frames = [
        _req(rid=7),
        {"type": "req_data", "id": 7, "data": base64.b64encode(b"part").decode()},
        _req(rid=7),
        {"type": "req_data", "id": 7, "data": "", "fin": True},
    ]
    ws = _FakeWS(frames)

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    errors = [f for f in ws.sent if f["type"] == "error"]
    assert [(f["code"], f["id"]) for f in errors] == [("bad_request_frame", 7)], ws.sent


def test_re_opening_an_open_id_does_not_dent_the_ceiling(monkeypatch) -> None:
    """The ceiling's arithmetic was the exploit: an accepted duplicate kept `len(buffers) + len(tasks)`
    exactly where it was, so hammering one id created proxy tasks for free (#960's second review).

    With two requests in flight against a ceiling of two, five duplicate `req` frames must each be
    refused and a genuinely new id must still be refused as `too_many_requests` — the duplicates neither
    add work nor free a slot.
    """
    monkeypatch.setattr(agent, "MAX_OPEN_REQUESTS", 2)
    engine, _ = _silent_engine()
    frames: list[dict] = []
    for rid in (1, 2):
        frames.append(_req(rid=rid))
        frames.append({"type": "req_data", "id": rid, "data": "", "fin": True})
    for _ in range(5):
        frames.append(_req(rid=1))
    frames.append(_req(rid=3))
    ws = _FakeWS(frames)

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())
    codes = [f["code"] for f in ws.sent if f["type"] == "error"]
    assert codes == ["bad_request_frame"] * 5 + ["too_many_requests"], ws.sent


@pytest.mark.parametrize("bad_id", [[], {}, "1", 1.5, True, None],
                         ids=["list", "dict", "string", "float", "bool", "missing"])
def test_a_request_id_that_is_not_an_integer_is_answered_not_raised(bad_id) -> None:
    """`buffers[rid] = …` with `rid = []` raises `TypeError`, and a raise here ends the tunnel (#960).

    `req_data` already refused a non-integer id; `req` asked only whether an id was present, so the one
    frame that indexes by it was the one left unguarded. A string or float id was worse than a raise: it
    was accepted, then never matched by the integer ids the router sends, so the request hung holding a
    buffer nothing could close. A `bool` is refused because Python calls `True` the integer 1.
    """
    engine, dials = _engine()
    frame = _req()
    frame["id"] = bad_id
    ws = _FakeWS([frame, {"type": "req_data", "id": 1, "data": "", "fin": True}])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())  # must not raise
    errors = [f for f in ws.sent if f["type"] == "error"]
    assert [f["code"] for f in errors] == ["bad_request_frame"], ws.sent
    assert errors[0]["id"] is None, f"a frame's arbitrary id was echoed back: {errors[0]}"
    assert dials == [], "a request with no usable id still reached the engine"


@pytest.mark.parametrize("bad_id", [[], {}, "1", True],
                         ids=["list", "dict", "string", "bool"])
def test_a_cancel_that_names_no_integer_request_is_answered_not_raised(bad_id) -> None:
    """`cancel` checked nothing at all: `buffers.pop([])` raised in the receive loop (#960).

    The second frame is the control — an integer id naming no request of this connection stays
    unanswered, as every unattributed frame does.
    """
    engine, dials = _engine()
    ws = _FakeWS([{"type": "cancel", "id": bad_id}, {"type": "cancel", "id": 4242}])

    async def go() -> None:
        await _serve(ws, engine, agent.get_logger("test"))

    asyncio.run(go())  # must not raise
    assert [f["code"] for f in ws.sent if f["type"] == "error"] == ["bad_frame"], ws.sent
    assert dials == []
