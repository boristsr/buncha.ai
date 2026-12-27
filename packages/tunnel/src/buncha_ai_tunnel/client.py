"""Agent tunnel client (§2.1, §4, §16.3).

Outbound WebSocket to the router's /tunnel endpoint. Handles the hello/welcome
handshake, app-level ping/pong, and multiplexed req/req_data → local-engine proxy
→ res/res_data. Reconnects with exponential backoff (1 s → 60 s) plus jitter.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import random
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import websockets
from structlog import get_logger

from . import __version__
from .buildinfo import agent_build

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
# Raw bytes per `res_data` frame (#960). The router sends request bodies in 4 MiB pieces
# (`tunnel.protocol.MAX_BODY_CHUNK_BYTES`) so base64 plus JSON stays under the 16 MiB frame cap; the
# answer side had no equivalent, and `aiter_bytes()` returns whatever the engine handed over. One
# oversized chunk is not one failed request — the frame is refused, the socket dies, and every other
# request multiplexed on that tunnel fails with it. The value matches the router's rather than being
# chosen here: the two sides have to agree, and this package ships without the router.
MAX_BODY_CHUNK_BYTES = 4 * 1024 * 1024


def redact_url(url: str) -> str:
    """A URL that is safe to log: credentials and query string removed (#274, #275)."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))


# What a failed connection means for the retry loop (#960). The old handler caught
# `ConnectionClosed` and `OSError` only, so a handshake refused at HTTP level — 403 for a rotated or
# revoked token, 401 for a bad one — raised `websockets.InvalidStatus`, escaped the loop, and exited the
# process. Under `--restart unless-stopped` that becomes an unretried, unbacked-off restart every few
# seconds against a router that will keep refusing it, on a machine nobody is watching.
# `WebSocketException` is the family: `InvalidStatus` and `InvalidMessage` are both inside it, and
# `ConnectionClosed` is a subclass of it, so the tuple below is a superset of what was caught before.
RETRYABLE_CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    OSError, websockets.WebSocketException,
)
# Answers that will not change by asking again: the token is the thing being refused. Retrying is still
# right — an administrator may regenerate it — but at the capped interval, and said in those words.
PERMANENT_HANDSHAKE_STATUSES = frozenset({400, 401, 403, 404})


def handshake_refusal(exc: BaseException) -> int | None:
    """The HTTP status of a refused upgrade, or None when this is not a handshake refusal (#960)."""
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}
# What goes to the local engine: the hop-by-hop set plus the caller's cookies (#950). The router
# already strips cookies before it frames a request, so this is the second gate rather than the
# only one — an agent runs on someone else's host and reads a wire another door could write, and a
# `Cookie:` in that frame is a browser session credential for the router's own `/admin`. A cookie
# is not hop-by-hop, which is why this is a separate name and `HOP_BY_HOP` stays what it says.
DROP_TO_ENGINE = HOP_BY_HOP | {"cookie"}

# What a frame may ask the local engine for (#960). `engine` is built with `base_url=engine_url`, and
# httpx lets an absolute URL replace that base: a frame naming `http://169.254.169.254/latest/meta-data/`
# would be dialled instead of the operator's engine, turning the agent into an SSRF proxy on the
# inference host. The router sends only engine API paths today — but the agent runs on someone else's
# machine and reads a wire another door could write, which is the same reasoning that makes the cookie
# gate above the second gate rather than the only one.
ENGINE_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
ENGINE_PATH_MAX = 2048

# What one request may make this client hold (#960). The router caps a request body at 64 MiB, so a
# larger one is not something the router forwarded; overridable for an operator whose engine really
# takes bigger multimodal uploads. Before this, `buf["body"] +=` grew for as long as the peer kept
# sending frames, so a router that had been taken over — or one with a bug — could empty the
# inference host's RAM with frames alone, without the engine being asked anything.
MAX_REQUEST_BODY_BYTES = int(os.environ.get("TUNNEL_MAX_REQUEST_BODY_BYTES", str(64 * 1024 * 1024)))
# How many requests may be open at once, counting the ones whose body has arrived and are answering as
# well as the ones still accumulating. Legitimate per-server concurrency is bounded by the router's own
# slots for this row, so nobody serving real traffic reaches this; it is the ceiling that stops a peer
# opening request ids forever, each one holding a buffer or a task. Counting only the buffers was the
# bypass: `req` + `fin` moves a request into `tasks`, so an engine that never answered cost nothing.
MAX_OPEN_REQUESTS = 512


def _frame_id(value: Any) -> int | None:
    """The request id a frame may name, or None when it names something that is not one (#960).

    A list or dict id is unhashable, so `buffers[rid]` raised inside the receive loop, and a raise here
    is #265's cost on the agent's side: the multiplexed connection ends with every other request on it.
    A string or float id was accepted, then never matched by the integer ids the router really sends, so
    the request hung holding a buffer nothing could close. `bool` is excluded because Python counts
    `True` as the integer 1, and a peer greeting with `{"id": true}` should be refused, not served as
    request 1.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def engine_request_path(path: Any) -> str | None:
    """The engine path a frame may name, or None when it names anything else (#960).

    Relative, exactly one leading slash, no scheme, no authority, no credentials, no control character,
    and bounded in length. `urlsplit` is the parser because the check has to be about the URL's parts
    rather than about a prefix: `\\evil.example` starts with a slash and is not a path, and an absolute
    URL is precisely what overrides `base_url`.
    """
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return None
    if len(path) > ENGINE_PATH_MAX or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return None
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.username or parts.password:
        return None
    return path


async def _proxy(ws, engine: httpx.AsyncClient, rid: int, method: str, path: str,
                 headers: list[list[str]], body: bytes, log) -> None:
    """Forward one request to the local engine and stream the response back.

    The frame's method and path are checked before anything is dialled (#960): this client's base URL is
    the operator's engine, and an absolute path would replace it.
    """
    if method.upper() not in ENGINE_METHODS or engine_request_path(path) is None:
        log.warning("frame_refused", id=rid, method=method, path=redact_url(str(path)))
        try:
            await ws.send(json.dumps({
                "type": "error", "id": rid, "code": "bad_request_frame",
                "message": "the tunnel may name only a relative engine path and one of "
                           f"{sorted(ENGINE_METHODS)}",
            }))
        except Exception:
            pass
        return
    try:
        fwd = [(k, v) for k, v in headers if k.lower() not in DROP_TO_ENGINE]
        async with engine.stream(method, path, content=body, headers=fwd) as resp:
            await ws.send(json.dumps({
                "type": "res", "id": rid, "status": resp.status_code,
                "headers": [[k, v] for k, v in resp.headers.items()],
            }))
            # A ceiling on each frame, not a size to read up to. A 9 MiB chunk becomes ~12 MiB of base64
            # inside a JSON frame, over the cap the connection is read with (#960) — but passing that
            # constant to `aiter_bytes` capped nothing and cost streaming: httpx yields when the requested
            # size *fills*, so every answer under 4 MiB, which is every chat completion, was held until
            # the engine closed the response and reached the client as one burst at the end of generation
            # (#1157). Unsized yields one chunk per engine read; slicing that chunk keeps the ceiling and
            # lets the tokens flow as the engine produces them.
            async for chunk in resp.aiter_bytes():
                for i in range(0, len(chunk), MAX_BODY_CHUNK_BYTES):
                    await ws.send(json.dumps({
                        "type": "res_data", "id": rid,
                        "data": base64.b64encode(chunk[i:i + MAX_BODY_CHUNK_BYTES]).decode("ascii"),
                        "fin": False,
                    }))
            await ws.send(json.dumps({"type": "res_data", "id": rid, "data": "", "fin": True}))
    except Exception as exc:  # engine unreachable / bad request
        log.warning("proxy_error", id=rid, error=str(exc))
        try:
            await ws.send(json.dumps({
                "type": "error", "id": rid, "code": "proxy_error", "message": str(exc),
            }))
        except Exception:
            pass


async def _serve(ws, engine: httpx.AsyncClient, log) -> None:
    buffers: dict[int, dict] = {}
    tasks: dict[int, asyncio.Task[None]] = {}  # rid -> in-flight proxy task (for cancellation)

    async for raw in ws:
        # Every frame is checked before it is acted on (#960), for the reason #265 found on the
        # router's side: an exception raised inside this loop ends the multiplexed connection, and
        # with it every other request riding on it. `json.loads` faults on text that is not JSON, and
        # `.get` faults on JSON that is not an object — both were reachable, because the router is not
        # the only thing that can write this socket.
        try:
            msg = json.loads(raw)
        except Exception as exc:
            log.warning("frame_refused", reason="not_json", error=type(exc).__name__)
            await ws.send(json.dumps({
                "type": "error", "code": "bad_frame", "id": None,
                "message": "frame is not JSON",
            }))
            continue
        if not isinstance(msg, dict):
            log.warning("frame_refused", reason="not_an_object", shape=type(msg).__name__)
            await ws.send(json.dumps({
                "type": "error", "code": "bad_frame", "id": None,
                "message": "expected a JSON object",
            }))
            continue
        mtype = msg.get("type")
        if mtype == "welcome":
            log.info("welcome", server_id=msg.get("server_id"),
                     heartbeat_interval=msg.get("heartbeat_interval"))
        elif mtype == "ping":
            await ws.send(json.dumps({"type": "pong", "ts": msg.get("ts")}))
        elif mtype == "pong":
            pass
        elif mtype == "req":
            rid = _frame_id(msg.get("id"))
            method = msg.get("method")
            path = msg.get("path")
            if (
                rid is None
                or not isinstance(method, str)
                or method.upper() not in ENGINE_METHODS
                or engine_request_path(path) is None
            ):
                # A frame the agent cannot serve is answered, not raised: an exception here ends the
                # whole multiplexed connection and fails every other request riding on it (#960).
                await ws.send(json.dumps({
                    "type": "error", "id": rid, "code": "bad_request_frame",
                    "message": "req must carry an integer id, an allowed method, and a relative "
                               "engine path",
                }))
                continue
            if rid in buffers or rid in tasks:
                # One id, one request. The router takes these ids from a per-connection counter and does
                # not reissue one while its request is open, so a second `req` for an open id is not a
                # retry: accepting it re-opened work that was already counted. `fin` would then overwrite
                # `tasks[rid]`, leaving the first proxy task running with nothing pointing at it, and that
                # task's done-callback popped the *newer* entry — work the ceiling stopped counting and
                # `cancel` could no longer reach. Re-opening a still-buffering id was the other half: it
                # reset the body counter, so `MAX_REQUEST_BODY_BYTES` restarted for that id (#960).
                log.warning("frame_refused", reason="duplicate_id", id=rid,
                            open=len(buffers) + len(tasks))
                await ws.send(json.dumps({
                    "type": "error", "id": rid, "code": "bad_request_frame",
                    "message": f"req id {rid} is already open on this connection",
                }))
                continue
            if len(buffers) + len(tasks) >= MAX_OPEN_REQUESTS:
                # Refused rather than queued: an id opened here is a buffer held until its `fin`, and
                # then a task until the engine has answered (#960). Accepting frame after frame is how
                # this client ran out of memory, and the router sees its own request fail and retries
                # like any other engine refusal.
                open_requests = len(buffers) + len(tasks)
                log.warning("frame_refused", reason="too_many_open", id=rid, open=open_requests)
                await ws.send(json.dumps({
                    "type": "error", "id": rid, "code": "too_many_requests",
                    "message": f"this agent is already holding {MAX_OPEN_REQUESTS} requests",
                }))
                continue
            buffers[rid] = {
                "method": method, "path": path,
                "headers": msg.get("headers", []), "body": bytearray(),
            }
        elif mtype == "req_data":
            rid = _frame_id(msg.get("id"))
            if rid is None:
                await ws.send(json.dumps({
                    "type": "error", "code": "bad_frame", "id": None,
                    "message": "req_data 'id' must be an integer",
                }))
                continue
            buf = buffers.get(rid)
            if buf is None:
                # The router's rule for a frame naming no request of this connection: log it and carry
                # on. A refusal would answer something the agent cannot correlate with work it has.
                log.warning("frame_unattributed", frame_type="req_data", request_id=rid,
                            open=len(buffers))
                continue
            if msg.get("data"):
                try:
                    payload = base64.b64decode(msg["data"])
                except Exception as exc:
                    await ws.send(json.dumps({
                        "type": "error", "id": rid, "code": "bad_frame",
                        "message": f"req_data 'data' is not base64: {type(exc).__name__}",
                    }))
                    continue
                buf["body"] += payload
                if len(buf["body"]) > MAX_REQUEST_BODY_BYTES:
                    # The request is dropped, not truncated: an engine handed half a body would answer
                    # something nobody asked for, and the bytes are already costing the host (#960).
                    buffers.pop(rid, None)
                    log.warning("frame_refused", reason="body_too_large", id=rid,
                                limit_bytes=MAX_REQUEST_BODY_BYTES)
                    await ws.send(json.dumps({
                        "type": "error", "id": rid, "code": "body_too_large",
                        "message": f"request body exceeds {MAX_REQUEST_BODY_BYTES} bytes",
                    }))
                    continue
            if msg.get("fin"):
                task = asyncio.create_task(
                    _proxy(ws, engine, rid, buf["method"], buf["path"],
                           buf["headers"], bytes(buf["body"]), log)
                )
                tasks[rid] = task

                def _forget(_task: asyncio.Task[None], _rid: int = rid) -> None:
                    tasks.pop(_rid, None)

                task.add_done_callback(_forget)
                buffers.pop(rid, None)
        elif mtype == "cancel":
            # Client disconnected upstream: abort the in-flight engine request so the
            # engine stops generating and the slot is released (§5 step 8, §7).
            rid = _frame_id(msg.get("id"))
            if rid is None:
                # Same rule as `req_data`: an id that is not an integer is refused, not looked up.
                # `buffers.pop([])` raised `TypeError` here, which is the raise this loop exists to
                # avoid (#960). Refused with an answer rather than skipped, so the peer's malformed
                # frame is not silently indistinguishable from one that named nothing.
                await ws.send(json.dumps({
                    "type": "error", "code": "bad_frame", "id": None,
                    "message": "cancel 'id' must be an integer",
                }))
                continue
            buffers.pop(rid, None)
            pending = tasks.pop(rid, None)
            if pending is not None and not pending.done():
                pending.cancel()
        elif mtype == "error":
            log.warning("router_error", code=msg.get("code"), message=msg.get("message"))

    for task in tasks.values():
        task.cancel()


async def connect_and_run(router_url: str, tunnel_token: str, engine_url: str,
                          agent_version: str | None = None) -> None:
    """Connect, serve, and reconnect forever with capped exponential backoff.

    `agent_version` defaults to this package's own version rather than a literal: the value exists to be
    believed on someone else's screen, and a second copy of the number to keep in step is how it would
    start lying (#626).
    """
    log = get_logger("agent")
    version = agent_version or __version__
    # Read once: the stamp cannot change under a running process, and a host that reports `unknown`
    # should keep reporting it for the life of this connection rather than only on the first hello.
    build = agent_build()
    backoff = 1.0
    # The engine's Authorization header (if any) arrives with each request from the
    # router and is relayed by _proxy; the agent itself stores no engine key.
    async with httpx.AsyncClient(base_url=engine_url, timeout=None) as engine:
        while True:
            try:
                async with websockets.connect(
                    router_url,
                    additional_headers={"Authorization": f"Bearer {tunnel_token}"},
                    max_size=MAX_MESSAGE_BYTES,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    log.info("connected", router_url=redact_url(router_url),
                             engine_url=redact_url(engine_url),
                             agent_version=version, agent_build=build.as_log())
                    backoff = 1.0  # reset after a successful connect
                    # `agent_build` is new (#626) and the hello frame is not version-gated: a router
                    # older than this ignores the extra key, and an agent older than this sends no such
                    # key, so both directions have to work with the field simply absent.
                    await ws.send(json.dumps({
                        "type": "hello", "v": PROTOCOL_VERSION,
                        "agent_version": version, "engine_url": engine_url,
                        "agent_build": build.as_frame(),
                    }))
                    await _serve(ws, engine, log)
            except asyncio.CancelledError:
                raise
            except RETRYABLE_CONNECTION_ERRORS as exc:
                status = handshake_refusal(exc)
                if status is not None:
                    # Said as what to fix rather than as a dropped socket: a rotated token looks exactly
                    # like a network failure in a log that only says "disconnected" (#960).
                    log.warning(
                        "handshake_refused", status=status, error=str(exc),
                        token_may_need_regenerating=status in PERMANENT_HANDSHAKE_STATUSES,
                        reconnect_in_s=round(backoff, 1),
                    )
                else:
                    log.warning("disconnected", error=str(exc), reconnect_in_s=round(backoff, 1))
            delay = backoff + random.uniform(0, backoff * 0.25)
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 60.0)
