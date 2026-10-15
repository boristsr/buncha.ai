"""TunnelTransport — an httpx.AsyncBaseTransport over a live tunnel connection (§7).

Routing code talks to a uniform transport interface; this one multiplexes requests
onto the server's WebSocket connection and streams responses back. Direct-mode
servers use the stock httpx transport (Phase 4).
"""
from __future__ import annotations

import asyncio

import httpx

from .protocol import b64e
from .registry import PendingRequest, registry


class _TunnelByteStream(httpx.AsyncByteStream):
    def __init__(self, pending: PendingRequest) -> None:
        self._pending = pending

    async def __aiter__(self):
        while True:
            chunk = await self._pending.data_queue.get()
            if chunk is None:
                break
            yield chunk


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
            await conn.send({
                "type": "req_data",
                "id": pending.id,
                "data": b64e(body),
                "fin": True,
            })
            status, headers = await asyncio.wait_for(pending.head, timeout=self.head_timeout)
        except asyncio.TimeoutError:
            conn.pending.pop(pending.id, None)
            raise httpx.ConnectTimeout(f"tunnel head timeout for server {self.server_id}", request=request)
        except BaseException:
            conn.pending.pop(pending.id, None)
            raise

        return httpx.Response(status, headers=headers, stream=_TunnelByteStream(pending))
