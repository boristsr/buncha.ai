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
from urllib.parse import urlsplit, urlunsplit

import httpx
import websockets
from structlog import get_logger

from . import __version__
from .buildinfo import agent_build

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 16 * 1024 * 1024


def redact_url(url: str) -> str:
    """A URL that is safe to log: credentials and query string removed (#274, #275)."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))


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


async def _proxy(ws, engine: httpx.AsyncClient, rid: int, method: str, path: str,
                 headers: list[list[str]], body: bytes, log) -> None:
    """Forward one request to the local engine and stream the response back."""
    try:
        fwd = [(k, v) for k, v in headers if k.lower() not in DROP_TO_ENGINE]
        async with engine.stream(method, path, content=body, headers=fwd) as resp:
            await ws.send(json.dumps({
                "type": "res", "id": rid, "status": resp.status_code,
                "headers": [[k, v] for k, v in resp.headers.items()],
            }))
            async for chunk in resp.aiter_bytes():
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
            buffers[msg["id"]] = {
                "method": msg["method"], "path": msg["path"],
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
            except (websockets.ConnectionClosed, OSError) as exc:
                log.warning("disconnected", error=str(exc), reconnect_in_s=round(backoff, 1))
            delay = backoff + random.uniform(0, backoff * 0.25)
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 60.0)
