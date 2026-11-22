"""TunnelTransport — an httpx.AsyncBaseTransport over a live tunnel connection (§7).

Routing code talks to a uniform transport interface; this one multiplexes requests
onto the server's WebSocket connection and streams responses back. Direct-mode
servers use the stock httpx transport (Phase 4).

Uniformity is the contract: every failure this transport reports is an `httpx.HTTPError`
subclass, because the routing loop's failure branch reads that name and it is where a
failed attempt's queue slot is charged back (#264). The tunnel registry speaks builtin
`ConnectionError` for the link itself; the translation happens here, at the boundary
where a tunnel stops being a link and becomes an upstream.
"""
from __future__ import annotations

import asyncio

import httpx

from ..config import get_settings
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
                error = self._pending.error
                if error is not None and self._pending.overflowed:
                    # The registry refused this answer on the router's behalf (#266). Raised as it
                    # is rather than wrapped below: it is already on the transport's vocabulary,
                    # `proxy.body_limit.read_answer` renders it as the caller's `response_too_large`,
                    # and its message names the ceiling rather than the tunnel.
                    raise error
                if error is not None:
                    # A body that died mid-flight is a read failure, translated for the same reason
                    # `handle_async_request` translates the head failure (#264): the registry says
                    # "the link is gone" in builtin `ConnectionError` terms, and `_sse_stream` reads
                    # whatever arrives to build the terminal frame. Naming it `httpx.ReadError` keeps
                    # the whole tunnel on the transport vocabulary that every direct-mode failure
                    # already uses, so nothing downstream has to know which transport it is reading.
                    raise httpx.ReadError(
                        f"tunnel body failed for server {self._conn.server_id}: {error}"
                    ) from error
                break
            # Handing the chunk on is what frees the byte it was occupying in the registry's
            # per-request count (#266): the bound is on unread bytes, so a stream that is being
            # relayed never approaches it however long the generation runs.
            self._pending.consume(len(chunk))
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
    def __init__(self, server_id: int, *, head_timeout: float | None = None) -> None:
        # Read from settings unless a caller names a value (#432): the transport is built per
        # attempt, so a Settings-page edit reaches the next request without a restart, and one
        # number in `config.py` is the whole contract rather than a default duplicated here.
        self.server_id = server_id
        self.head_timeout = (
            get_settings().tunnel_head_timeout_s if head_timeout is None else head_timeout
        )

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
        except ConnectionError as exc:
            # Translate the tunnel's own failure into the transport vocabulary (#264). The registry
            # raises a builtin `ConnectionError` — "the link is gone" — which is right for its own
            # readers (`_heartbeat` and `acquire_slot`'s queued-waiter arm both catch that name), but
            # the dispatch loop's failure branch is `except httpx.HTTPError`, and a builtin error
            # skipped it. That single missed branch cost three things at once: the slot was never
            # released, so the server kept advertising capacity it could not use (#264's leaked
            # `Scheduler.active`), the caller got uvicorn's plaintext 500 instead of the router's
            # 502/503 envelope, and the request left no failure row. httpx's own error type enters
            # the existing branch and is charged back like any direct-mode connect failure.
            await _abort(conn, pending.id)
            raise httpx.ConnectError(
                f"tunnel failed for server {self.server_id}: {exc}", request=request
            ) from exc
        except BaseException:
            await _abort(conn, pending.id)
            raise

        return httpx.Response(status, headers=headers, stream=_TunnelByteStream(pending, conn))
