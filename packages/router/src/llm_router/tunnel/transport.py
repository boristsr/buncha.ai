"""TunnelTransport — an httpx.AsyncBaseTransport over a live tunnel connection (§7).

Routing code talks to a uniform transport interface; this one multiplexes requests
onto the server's WebSocket connection and streams responses back. Direct-mode
servers use the stock httpx transport (Phase 4).
"""
from __future__ import annotations

import asyncio

import httpx

from .protocol import MAX_BODY_CHUNK_BYTES, b64e
from .registry import PendingRequest, registry


async def _abort(conn, rid: int) -> None:
    """Best-effort: drop the pending slot and tell the agent to cancel the request."""
    conn.pending.pop(rid, None)
    if not conn.closed:
        try:
            await conn.send({"type": "cancel", "id": rid})
        except Exception:
            pass


class _TunnelByteStream(httpx.AsyncByteStream):
    def __init__(self, pending: PendingRequest, conn) -> None:
        self._pending = pending
        self._conn = conn
        self._finished = False

    async def __aiter__(self):
        while True:
            chunk = await self._pending.data_queue.get()
            if chunk is None:
                self._finished = True
                if self._pending.error is not None:
                    raise self._pending.error  # mid-stream failure → surfaced to the SSE layer
                break
            yield chunk

    async def aclose(self) -> None:
        """httpx calls this when the response is closed — including on client
        disconnect. If the body never completed, tell the agent to abort the
        in-flight engine request (§5 step 8, §7)."""
        if not self._finished and not self._conn.closed:
            try:
                await self._conn.send({"type": "cancel", "id": self._pending.id})
            except Exception:  # best-effort: connection may already be tearing down
                pass
        self._conn.pending.pop(self._pending.id, None)


class TunnelTransport(httpx.AsyncBaseTransport):
    def __init__(self, server_id: int, *, head_timeout: float = 30.0) -> None:
        self.server_id = server_id
        self.head_timeout = head_timeout

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        conn = registry.get(self.server_id)
        if conn is None or conn.closed:
            raise httpx.ConnectError(f"tunnel offline for server {self.server_id}", request=request)

        pending = conn.new_pending()
        try:
            await conn.send({
                "type": "req",
                "id": pending.id,
                "method": request.method,
                "path": request.url.raw_path.decode("ascii"),
                "headers": [[k, v] for k, v in request.headers.items()],
            })
            body = await request.aread()
            # One frame per MAX_BODY_CHUNK_BYTES of raw body, `fin` on the last. The agent
            # already concatenates frames, so this is a router-side change only; it is what
            # keeps a large multimodal request inside the 16 MB frame cap instead of
            # tearing the tunnel down (§4). An empty body still sends one empty fin frame.
            chunks = [
                body[i:i + MAX_BODY_CHUNK_BYTES]
                for i in range(0, len(body), MAX_BODY_CHUNK_BYTES)
            ] or [b""]
            for i, chunk in enumerate(chunks):
                await conn.send({
                    "type": "req_data",
                    "id": pending.id,
                    "data": b64e(chunk),
                    "fin": i == len(chunks) - 1,
                })
            status, headers = await asyncio.wait_for(pending.head, timeout=self.head_timeout)
        except TimeoutError as exc:
            await _abort(conn, pending.id)
            raise httpx.ConnectTimeout(f"tunnel head timeout for server {self.server_id}", request=request) from exc
        except BaseException:
            await _abort(conn, pending.id)
            raise

        return httpx.Response(status, headers=headers, stream=_TunnelByteStream(pending, conn))
