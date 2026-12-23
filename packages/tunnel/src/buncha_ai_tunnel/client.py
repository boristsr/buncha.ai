"""Agent tunnel client (§2.1, §4, §16.3).

Outbound WebSocket to the router's /tunnel endpoint. Handles the hello/welcome
handshake, app-level ping/pong, and multiplexed req/req_data → local-engine proxy
→ res/res_data. Reconnects with exponential backoff (1 s → 60 s) plus jitter.
"""
from __future__ import annotations

import asyncio
import base64
import json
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
            # Sized, not whatever the engine yields: a 9 MiB chunk becomes ~12 MiB of base64 inside a
            # JSON frame, which is over the cap the connection is read with (#960).
            async for chunk in resp.aiter_bytes(MAX_BODY_CHUNK_BYTES):
                await ws.send(json.dumps({
                    "type": "res_data", "id": rid,
                    "data": base64.b64encode(chunk).decode("ascii"), "fin": False,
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
        msg = json.loads(raw)
        mtype = msg.get("type")
        if mtype == "welcome":
            log.info("welcome", server_id=msg.get("server_id"),
                     heartbeat_interval=msg.get("heartbeat_interval"))
        elif mtype == "ping":
            await ws.send(json.dumps({"type": "pong", "ts": msg.get("ts")}))
        elif mtype == "pong":
            pass
        elif mtype == "req":
            rid = msg.get("id")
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
                    "message": "req must carry an id, an allowed method, and a relative engine path",
                }))
                continue
            buffers[rid] = {
                "method": method, "path": path,
                "headers": msg.get("headers", []), "body": bytearray(),
            }
        elif mtype == "req_data":
            rid = msg["id"]
            buf = buffers.get(rid)
            if buf is None:
                continue
            if msg.get("data"):
                buf["body"] += base64.b64decode(msg["data"])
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
            rid = msg.get("id")
            buffers.pop(rid, None)
            pending = tasks.pop(rid) if rid in tasks else None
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
