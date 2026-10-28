"""Slow-response guard (#221): make a slow handler a log line instead of a felt pause.

The report this came out of was a feeling — "pages aren't loading instantly anymore, about a second" —
with no page named and nothing on the server side that recorded a duration, so it could not be answered.
Measuring closed the first half (every admin page answers in 4–95 ms over the network against a fleet
carrying 437k request-log rows). This module is the other half: the router says out loud when it takes
long, so the next report is a line to grep rather than a pause somebody has to notice.

What is timed is the time to the *first byte* of the response. For an admin page that is auth +
handler + Jinja render — exactly the part the browser waits on before anything paints. A streamed
response is judged at its first chunk, so an SSE response that streams for ten minutes is never
reported as slow.

The guard covers the surfaces that have no per-request log of their own: the admin pages, the admin
REST API, the static assets and the health endpoints. The ``/v1`` proxy surface is deliberately left
out — the request log already records every request's duration, and a slow first byte there is the
engine's behavior (prefill, warm-handoff queueing), not a router fault: at a 300 ms default the guard
would report essentially every completion.

``slow_response_log_ms`` is a runtime knob: an operator hunting a regression can drop the threshold to
50 ms and quiet it again without a restart, and 0 turns the guard off entirely.
"""
from __future__ import annotations

import time
from collections.abc import Callable, MutableMapping
from typing import Any

from ..config import get_settings
from ..logging_config import get_logger

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]

# Owned by the request log (§11), and legitimately slow: engine prefill and the warm-handoff queue
# decide when its first byte arrives, so a threshold meaningful for a page is noise there (#221).
PROXY_SCOPE = "/v1"


class SlowResponseLog:
    """Pure ASGI middleware — deliberately not ``BaseHTTPMiddleware``.

    A BaseHTTPMiddleware wraps the response body in its own iterator, which buffers and re-frames
    streaming responses; timing a stream there measures the wrapper rather than the handler. Watching
    ``http.response.start`` is the single event that says "the handler is done and the answer is on its
    way", and it leaves the stream untouched.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Any, send: Callable) -> None:
        if scope["type"] != "http":  # websocket (the realtime path, #100) is not this guard's subject
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        threshold = get_settings().slow_response_log_ms
        if threshold <= 0 or path.startswith(PROXY_SCOPE):
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        reported = False

        async def send_wrapper(message: Message) -> None:
            nonlocal reported
            if message["type"] == "http.response.start" and not reported:
                reported = True
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                if elapsed_ms >= threshold:
                    # Resolved here rather than at import: `configure_logging()` installs a new
                    # processor chain and caches loggers on first use, so a module-level logger bound
                    # at startup keeps writing into a stale chain (the same reason health.py and
                    # discovery.py call get_logger() inside the function). Nothing is logged on the
                    # fast path, so this costs nothing until a response is actually slow.
                    # No query string, no headers: a log line about a slow page must not carry a
                    # token, a filter value or a model id the operator put in the URL.
                    get_logger("slow_log").warning(
                        "slow_response", method=scope.get("method"), path=path,
                        status=message["status"], first_byte_ms=round(elapsed_ms, 1),
                        threshold_ms=threshold,
                    )
            await send(message)

        await self.app(scope, receive, send_wrapper)
