"""GET /tunnel WebSocket endpoint (§4, §2.1).

Handshake: ``Authorization: Bearer tun-…`` (SHA-256 looked up). One connection per
server (a second closes the first). App-level ping/pong every 15 s; a server is
marked offline after 45 s of silence (half-open detection).
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import defaultdict
from collections.abc import Awaitable
from typing import Any

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from sqlmodel import select

from ..config import get_settings
from ..db import get_session_factory
from ..logging_config import get_logger, redact_url
from ..models import Server, ServerStatus, utcnow
from ..monitor.health import reset_server
from ..net import client_ip
from ..notify import ServerStatusChanged, emit, restart
from ..proxy.discovery import (
    HEALTH_CAUSE_TUNNEL_LINK_DOWN,
    HEALTH_CAUSE_TUNNEL_LINK_UP,
    discover_server,
    log_health_change,
)
from ..proxy.errors import OpenAIAPIError
from ..proxy.ratelimit import check_unauthenticated_ip_rate, refund_unauthenticated_ip_rate
from ..proxy.upstream_clients import close_server as close_server_clients
from ..routing import warmth
from ..routing.pins import pin_table
from ..routing.scheduler import scheduler_registry
from ..security import sha256_hex
from .protocol import OFFLINE_TIMEOUT_S, b64d, decode, parse_agent_build
from .registry import PendingRequest, TunnelConnection, registry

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


async def _set_status(
    server_id: int,
    new_status: ServerStatus,
    *,
    closed_by_code: int | None = None,
) -> ServerStatusChanged | None:
    """Write a server's status and, unless #703 mutes it, announce the flip on the notification bus.

    `closed_by_code` is the WebSocket close code this call is reacting to, when it is reacting to a
    close: 1012 says the ASGI server ended the tunnel because it is itself restarting. The write
    happens whatever the code — the row must say what the link is doing — and only the announcement
    is negotiated. A muted flip leaves its own log line behind.
    """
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
        # #739: the record of the flip, written whatever the bus does. A link the ASGI server
        # closed on shutdown is exactly the case where the record matters most and the
        # announcement must not fire — the close code on this line is what tells the two apart.
        log_health_change(
            change, logger_name="tunnel",
            cause=(HEALTH_CAUSE_TUNNEL_LINK_DOWN if new_status == ServerStatus.offline
                   else HEALTH_CAUSE_TUNNEL_LINK_UP),
            **({"close_code": closed_by_code} if closed_by_code is not None else {}),
        )
        # #703: two reasons this flip is the router's own restart rather than the fleet. A link the
        # ASGI server closed with 1012 ended because *this process* is going away; a machine this
        # process inherited is simply re-making the link its start interrupted. Either way the write
        # above stands and only the announcement is skipped, and this line is its record.
        reason: str | None = None
        if restart.muted_by_close_code(closed_by_code):
            reason = f"websocket_{closed_by_code}"
        elif restart.muted_by_restart(change):
            reason = "inherited_at_startup"
        if reason is not None:
            get_logger("tunnel").info(
                "notify_status_muted_after_restart", server_id=server_id,
                old_status=change.old_status, new_status=change.new_status, cause=reason,
                rule="a flip the router itself caused is not a fleet event (#703)",
            )
        else:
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


# How long one tunnel teardown step may take before the handler stops waiting for it. The same ceiling
# as `db.session_scope`'s teardown (#175), because it is the same class of step: an await that has to
# finish for the fleet's picture to be right, on a task whose link is being cancelled.
TEARDOWN_GUARD_S = 10.0


async def _cleanup_step(step: Awaitable[Any], *, name: str, server_id: int, log) -> bool:
    """Run one teardown step where neither an interruption nor a stall can leave the fleet wrong.

    `tunnel_ws`'s `finally` is the only owner of a machine's "the link is gone" bookkeeping, and two of
    its statements are awaits. A cancellation delivered at one of them aborts everything after it: the
    row goes on reading `online` for a socket that is gone, the registry keeps holding the dead
    connection, and callers parked in that machine's queue are never failed. That is #175's cancellation
    interaction on a different path, so it gets #175's shape — a shielded scope takes the step out of
    anyio's cancellation-delivery reach, and the deadline bounds a step that cannot finish.

    Each step is shielded and guarded **on its own**, rather than the whole cleanup inside one scope, and
    the order of the two calls in the handler is what makes that matter: a stalled outbound close must not
    be able to starve the status write, which is the statement the rest of the router reads.

    Returns whether the step completed. A step that timed out is recorded and the cleanup carries on —
    the handler is allowed to die, and letting one stalled step go is what lets the other still run.
    Anything else the step raises travels out unchanged: this is not a place to hide a real fault.
    """
    try:
        with anyio.CancelScope(shield=True), anyio.fail_after(TEARDOWN_GUARD_S):
            await step
    except TimeoutError:
        log.warning(
            "tunnel_teardown_step_timed_out",
            server_id=server_id,
            step=name,
            guard_s=TEARDOWN_GUARD_S,
            rule="one teardown step may not hold the fleet's picture of a machine open (#999)",
        )
        return False
    return True


def _pending_id(conn: TunnelConnection, msg: dict) -> int | None:
    """The request this frame refers to, or None when it refers to nothing (#265).

    A bool is deliberately not an id: `True == 1`, so `{"id": true}` would otherwise fail this
    connection's first request. Anything the connection never issued is the agent's confusion to
    explain, not the router's to act on — acting on it is what turned one frame into everyone's
    failure (#263).
    """
    rid = msg.get("id")
    if isinstance(rid, int) and not isinstance(rid, bool) and rid in conn.pending:
        return rid
    return None


# An HTTP header name, RFC 9110's token production and nothing else (#960). Anything outside it —
# including the space, colon, CR and LF that a name may not hold — is a name no ASGI layer can write.
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")


def _is_relayable_value(value: str) -> bool:
    """A header value both layers of the relay accept: printable ASCII, plus HTAB (#960).

    The pair is handed to `httpx.Response(status, headers=…)` in `TunnelTransport`, and httpx 0.28
    encodes header values as ASCII, so a value carrying a non-ASCII character raises
    `UnicodeEncodeError` out of `handle_async_request`. That is #264's failure class exactly — a
    non-`httpx` error skips the dispatch loop's failure branch, so the slot is never released and the
    caller gets uvicorn's plaintext 500 instead of the router's envelope.

    What survives httpx is then written by uvicorn through h11, which rejects a value containing CR or
    LF with `LocalProtocolError`. That is response splitting against whoever reads the relayed answer,
    and it fails *while the response is being written*: #267 forwards only `content-type` and
    `retry-after`, and both are refused here rather than half-sent there.
    """
    return all(ch == "\t" or 0x20 <= ord(ch) <= 0x7E for ch in value)


def _is_header_pair(pair: object) -> bool:
    """One `[name, value]` pair this router can put on a response (#960).

    Shape was #265's find; this is the byte half of the same frame. The name is RFC 9110's token
    production and nothing else — the space, colon, CR and LF a name may not hold are exactly the bytes
    that let one frame become two responses.
    """
    if not (isinstance(pair, (list, tuple)) and len(pair) == 2):
        return False
    name, value = pair
    if not isinstance(name, str) or not isinstance(value, str):
        return False
    return _HEADER_NAME.match(name) is not None and _is_relayable_value(value)


def _is_response_status(value: object) -> bool:
    """A status the router can put on the caller's response (#960).

    `bool` is excluded because `isinstance(True, int)` is true and `True` is not a status: relayed, the
    caller's response line reads `True`. The range is what the two relay layers agree on — h11 accepts a
    response status of 200 to 999, and uvicorn looks the reason phrase up in a table that covers 100 to
    599 — so 200 to 599 is what survives both. Outside it the fault is raised while the response is
    being written, after the status line, rather than refused as the bad frame it is.
    """
    return isinstance(value, int) and not isinstance(value, bool) and 200 <= value <= 599


def _is_header_pairs(value: object) -> bool:
    """The shape `resolve_head` unpacks: a list of two-element string pairs (#265).

    `headers: "x"` used to raise AttributeError inside the registry. A structurally legal frame
    whose payload is wrong is the same class of bug as an undecodable body.
    """
    if not isinstance(value, list):
        return False
    return all(_is_header_pair(pair) for pair in value)


async def _refuse_frame(
    conn: TunnelConnection, log, frame_id: int | None, reason: str, detail: str
) -> None:
    """Answer a frame the router cannot use, and keep the connection open (#265).

    The distinction is the whole ticket. Before this, a frame that raised while being read escaped
    `_receive_loop` into `tunnel_ws`'s `finally`, which does what a real disconnect does: closes the
    socket, fails every multiplexed request, fails the server's queue, drops its pins and marks the
    host **offline** — with #32's offline backoff behind it, so even a fast reconnect can be refused
    for a while. One mistyped frame read as its host going away.

    The `id` rides along for the reason #263 gave: a refusal the agent cannot correlate with a
    request is a refusal it cannot act on. `detail` names the shape that was expected and never
    echoes the frame's payload, which can carry a user's prompt.
    """
    log.warning(
        "tunnel_bad_frame",
        server_id=conn.server_id,
        frame_id=frame_id,
        reason=reason,
        detail=detail[:160],
        pending=len(conn.pending),
    )
    await conn.send({
        "type": "error", "code": "bad_frame", "message": detail, "id": frame_id,
    })


def _unattributed(conn: TunnelConnection, log, frame_type: str, msg: dict) -> None:
    """Record a frame that names no request of this connection (#265), answering nothing."""
    log.warning(
        "tunnel_frame_unattributed",
        server_id=conn.server_id,
        frame_type=frame_type,
        request_id=msg.get("id"),
        pending=len(conn.pending),
    )


async def _drop_overflowed_answer(conn: TunnelConnection, log, pr: PendingRequest) -> None:
    """Tell the agent to stop producing an answer the router has already refused (#266).

    The registry has failed this one request — its unread bytes passed `max_response_body_bytes` —
    and nothing else on the connection is harmed: no other request sees an error, no slot is burned,
    the server stays online (#263's and #265's distinction applies here too). What is still owed is
    the `cancel`, which makes the agent drop its in-flight engine request, so an answer nobody is
    going to read stops costing the engine its capacity. Best-effort: a link that is tearing down
    cannot take the frame, and the request is already failed either way.

    Never logs the bytes themselves — they are a user's answer.
    """
    log.warning(
        "tunnel_answer_overflow",
        server_id=conn.server_id,
        request_id=pr.id,
        unread_bytes=pr.unread_bytes,
        limit_bytes=pr.limit_bytes,
        pending=len(conn.pending),
    )
    if not conn.closed:
        try:
            await conn.send({"type": "cancel", "id": pr.id})
        except Exception:  # best-effort, as in `TunnelTransport._abort`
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
        # Every frame is validated before it is acted on (#265). This loop is the agent's entire
        # interface with the router, so anything that raises here is charged to the host as though
        # the host had vanished — which is exactly why nothing here may raise.
        try:
            msg = decode(raw)
        except Exception as exc:  # json.JSONDecodeError on a text frame that is not JSON
            await _refuse_frame(conn, log, None, "not_json",
                                 f"frame is not JSON: {type(exc).__name__}")
            continue
        if not isinstance(msg, dict):
            await _refuse_frame(conn, log, None, "not_an_object",
                                 f"expected a JSON object, got {type(msg).__name__}")
            continue
        mtype = msg.get("type")
        if mtype == "ping":
            await conn.send({"type": "pong", "ts": msg.get("ts")})
        elif mtype == "pong":
            pass
        elif mtype == "res":
            rid = _pending_id(conn, msg)
            if rid is None:
                _unattributed(conn, log, "res", msg)
            elif not _is_response_status(msg.get("status")):
                await _refuse_frame(conn, log, rid, "bad_head",
                                     "res 'status' must be an HTTP status between 200 and 599")
            elif not _is_header_pairs(msg.get("headers", [])):
                await _refuse_frame(conn, log, rid, "bad_head",
                                     "res 'headers' must be a list of [name, value] pairs")
            else:
                conn.resolve_head(rid, msg["status"], msg.get("headers", []))
        elif mtype == "res_data":
            rid = _pending_id(conn, msg)
            if rid is None:
                _unattributed(conn, log, "res_data", msg)
                continue
            data = msg.get("data", "")
            if not isinstance(data, str):
                await _refuse_frame(conn, log, rid, "bad_body",
                                     "res_data 'data' must be a base64 string")
                continue
            try:
                payload = b64d(data)
            except Exception as exc:  # binascii.Error / UnicodeEncodeError
                await _refuse_frame(conn, log, rid, "bad_body",
                                     f"res_data 'data' is not base64: {type(exc).__name__}")
                continue
            overflowed = conn.push_data(rid, payload, bool(msg.get("fin")))
            if overflowed is not None:
                await _drop_overflowed_answer(conn, log, overflowed)
        elif mtype == "error":
            # Fail only the request this frame names (#263). An `error` frame with no id, a
            # non-integer id, or one this connection never issued used to fall through to
            # failing *every* pending request — a plaintext 500 to calls other accounts were
            # carrying on a shared server, and their queue slots burned with them. Nothing else
            # on this connection is harmed by such a frame, so the honest response is to record
            # the misbehaviour and carry on: the agent asked for something that is not ours.
            code = msg.get("code", "error")
            message = msg.get("message", "")
            rid = _pending_id(conn, msg)
            if not (rid is not None and conn.fail(rid, code, message)):
                log.warning(
                    "tunnel_error_frame_unattributed",
                    server_id=conn.server_id,
                    request_id=msg.get("id"),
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



# #1061: bounded pre-hello pressure. A resolved tunnel token may hold at most this many sockets
# per server row while they wait for their first `hello` frame; the 10 s hello window is unchanged.
MAX_PRE_HELLO_PER_SERVER = 2
PRE_HELLO_WINDOW_S = 10.0
_pre_hello_counts: dict[int, int] = defaultdict(int)


def reset_pre_hello_counts() -> None:
    """Drop the in-process pre-hello socket counters (used by tests)."""
    _pre_hello_counts.clear()


def pre_hello_count(server_id: int) -> int:
    return _pre_hello_counts.get(server_id, 0)


def _release_pre_hello(server_id: int) -> None:
    remaining = _pre_hello_counts.get(server_id, 0) - 1
    if remaining > 0:
        _pre_hello_counts[server_id] = remaining
    else:
        _pre_hello_counts.pop(server_id, None)


def _peer_ip(websocket: WebSocket) -> str | None:
    """Client address for the unauthenticated address bucket, tolerant of test doubles (#1061)."""
    if getattr(websocket, "client", None) is None:
        return None
    return client_ip(websocket, trusted_proxies=get_settings().trusted_proxy_cidrs)


@router.websocket("/tunnel")
async def tunnel_ws(websocket: WebSocket) -> None:
    log = get_logger("tunnel")
    peer_ip = _peer_ip(websocket)

    # #1061 D: charge the existing unauthenticated address bucket before the token lookup, so an
    # anonymous flood cannot turn upgrade attempts into unbounded database reads. A token that
    # resolves gets its token back (below), matching every other surface's bucket semantics.
    try:
        check_unauthenticated_ip_rate(peer_ip)
    except OpenAIAPIError as exc:
        retry = (exc.headers or {}).get("retry-after", "1")
        log.warning("tunnel_rate_limited", ip=peer_ip, retry_after=retry)
        await websocket.close(
            code=status.WS_1013_TRY_AGAIN_LATER,
            reason=f"rate limited; retry after {retry}s",
        )
        return

    auth = websocket.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    raw_token = auth[len("bearer ") :].strip()
    server = await _lookup_server(raw_token)
    if server is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    refund_unauthenticated_ip_rate(peer_ip)

    # #1061 B: cap sockets waiting for `hello` per server row. Kept until the hello is validated (or
    # the refusal returns), so a token holder cannot stack tasks/fds for the full 10 s window.
    waiting = _pre_hello_counts.get(server.id, 0)
    if waiting >= MAX_PRE_HELLO_PER_SERVER:
        log.warning("tunnel_pre_hello_limited", server_id=server.id, open=waiting,
                    limit=MAX_PRE_HELLO_PER_SERVER)
        await websocket.close(
            code=status.WS_1013_TRY_AGAIN_LATER,
            reason=f"too many tunnels waiting for hello; retry after {int(PRE_HELLO_WINDOW_S)}s",
        )
        return
    _pre_hello_counts[server.id] = waiting + 1
    conn = TunnelConnection(websocket, server.id)
    try:
        await websocket.accept()

        # Expect hello before welcome — and say so on the wire rather than by faulting. Every frame on the
        # receive loop is validated because a raise there is charged as a disconnect (#265), and this first
        # read predates the loop while holding the same contract: `decode` raises on text that is not JSON,
        # and `hello.get` raises on a frame that is JSON but not an object (a list, a bare string). Both
        # propagated out of the handler, which is the teardown path — so a peer that greeted with `hello
        # there` was treated as a machine that had arrived and then vanished (#960).
        try:
            raw_hello = await asyncio.wait_for(websocket.receive_text(), timeout=PRE_HELLO_WINDOW_S)
        except (TimeoutError, WebSocketDisconnect):
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        try:
            hello = decode(raw_hello)
        except Exception as exc:
            log.info("tunnel_hello_not_json", server_id=server.id, error=type(exc).__name__)
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        if not isinstance(hello, dict):
            log.info("tunnel_hello_not_an_object", server_id=server.id, shape=type(hello).__name__)
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        if hello.get("type") != "hello":
            await conn.send({"type": "error", "code": "expected_hello", "message": "expected hello"})
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
    finally:
        _release_pre_hello(server.id)

    # Re-check the credential now that this coroutine has waited (#948). The lookup above ran before
    # `accept()`, and `revoke` / `regenerate-token` can land inside the up-to-10 s wait for `hello`: a
    # peer that opens the socket and says nothing is not in the registry, so `_close_live` has nothing to
    # close and the revocation it was reacting to never reaches this connection. Registering on the
    # strength of a check that predates the revocation is what makes the kill switch fail — the revoked
    # machine goes on taking callers' prompts and the per-request engine key, and after a rotation
    # `register()` closes the connection it replaces, so the late arrival evicts the agent the new token
    # was minted for instead of being refused.
    #
    # The same lookup answers, and the id comparison is not decoration: a cleared hash answers `None`, a
    # rotated one answers nothing that matches this socket's bearer string, and requiring
    # `current.id == server.id` means everything below — `_set_status`, discovery, the `welcome` frame —
    # acts on the row this connection was accepted for rather than a stale one.
    current = await _lookup_server(raw_token)
    if current is None or current.id != server.id:
        log.info("tunnel_token_revoked_before_registration", server_id=server.id)
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    server = current

    await registry.register(conn)
    # What the host says it is running (#626). Read after the type check, because `hello` is a frame a
    # peer writes: `parse_agent_build` tolerates anything, and nothing below this line may decide
    # anything with the result — the tunnel is already accepted by its token at this point, and an
    # agent's self-report is not evidence about the machine. It is stored for the server card only.
    #
    # Only when the frame says something. An agent older than the field reports neither key, and that is
    # a third fact worth keeping apart from "reported, nothing known": recorded as `None` the card says
    # nothing at all, rather than showing `agent unknown` to an operator who would then go looking for a
    # build stamp on a host whose agent has never had one to read.
    if "agent_build" in hello or "agent_version" in hello:
        conn.agent_build = parse_agent_build(hello)
    status_change = await _set_status(server.id, ServerStatus.online)
    reset_server(server.id)  # a fresh connection clears any stale health-failure count (§11)
    if status_change is not None:
        # #132: link down→up means the agent reconnected — typically after its engine or
        # host restarted. Warmth learned before the drop is not trustworthy anymore.
        warmth.invalidate_server(server.id)
    # The agent names its own engine URL, so this value is not under the router's validation: an
    # agent pointed at `http://user:password@engine` would otherwise print that password into the
    # startup record (#275). Only the part an operator needs is kept — which host this tunnel dials.
    log.info(
        "tunnel_connected",
        server_id=server.id,
        engine_url=redact_url(str(hello.get("engine_url") or "")),
        # The host's own account of its build (#626), logged at the moment it is worth having: a deploy
        # that did not restart the agent is exactly the case an operator is trying to see, and after the
        # fact it is indistinguishable from one that did. Absent for an agent older than the field.
        agent_build=conn.agent_build.as_log() if conn.agent_build else "not-reported",
        agent_version=conn.agent_build.version if conn.agent_build else None,
    )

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
    closed_by_code: int | None = None
    try:
        await _receive_loop(conn, log)
    except WebSocketDisconnect as exc:
        # The code matters (#703): 1012 is the ASGI server saying "I am restarting", which is the
        # router's own news and not the machine's. Any other code — or the loop ending without a
        # code, on a silence timeout — is a link that really went away, and is announced as usual.
        closed_by_code = exc.code
    finally:
        ping_task.cancel()
        discover_task.cancel()
        registry.unregister(server.id, conn)
        conn.closed = True
        conn.fail_all(ConnectionError("tunnel closed"))
        # Everything after this point is a verdict about the **machine**, and #692's replacement makes
        # it possible for that verdict to be wrong. When a second tunnel presents the same token,
        # `register` marks the older connection closed and that handler now runs this `finally` while a
        # live newer link is serving the same row. Run unconditionally, the cleanup below took that row
        # offline for a socket that had not gone anywhere, failed the queue its callers were parked in,
        # dropped its conversation pins, and closed the outbound client the new connection is using: one
        # agent restarting cost that machine every request in its queue (#960).
        #
        # `unregister` above deletes the entry only when this connection is the one held, so what it
        # leaves behind answers the question exactly. A holder that is not this connection means the row
        # is live and this handler has no verdict to make — it records the supersession and leaves. The
        # replaced connection's own pending requests are already failed by `register`, with *"replaced by
        # a newer connection"*, so the `fail_all` above is not what this branch protects.
        holder = registry.get(server.id)
        if holder is not None and holder is not conn:
            log.info(
                "tunnel_teardown_superseded",
                server_id=server.id,
                holder_open=not holder.closed,
                close_code=closed_by_code,
                rule="a link replaced by a newer one is not the machine going away (#960)",
            )
        else:
            # Fail queued requests and drop pins for a server that just went offline (§6.2, §6.4).
            scheduler_registry.fail_server(server.id, ConnectionError("tunnel closed"))
            pin_table.invalidate_server(server.id)
            # #529: and drop the per-server outbound client, which is the third of the close owners the
            # ruling named (disabled, deleted, **link closed**). What closed here is the entry, not a
            # socket: a tunnel row's client wraps `TunnelTransport`, whose connection is the WebSocket
            # unregistered two lines above, so there is no pool underneath it. Asking again after the
            # agent returns builds a fresh one, which is the point — this process should not be holding
            # transport state for a machine it can no longer reach, and a reconnect is exactly when the
            # row's facts move.
            #
            # The two awaits below are the reason #999 exists: an interruption delivered at either one
            # used to skip the rest, so the row kept reading `online` for a socket that was gone. Each
            # runs through `_cleanup_step`, and the close is deliberately *before* the write only because
            # that is the order this path has always had — the guard on each step is what means a stalled
            # close can no longer cost the write.
            await _cleanup_step(close_server_clients(server.id), name="close_server_clients",
                                server_id=server.id, log=log)
            await _cleanup_step(
                _set_status(server.id, ServerStatus.offline, closed_by_code=closed_by_code),
                name="set_status_offline", server_id=server.id, log=log,
            )
            log.info("tunnel_disconnected", server_id=server.id, close_code=closed_by_code)
