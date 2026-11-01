"""Browser-facing hardening headers (#281): what the router tells a browser about a response.

Before this, the router put nothing of the sort on any response. Measured across 15 read-only GETs —
pages, JSON, a static asset, the docs pages, two unauthenticated refusals — the complete header set on
`/` was `date`, `server`, `content-length`, `content-type`, `set-cookie`: five lines about a page that
controls the fleet. #105's review found no XSS sink (autoescape is on, the single `| safe` is fed only
numbers), so these are defence-in-depth for a template change that has not happened yet — which is
exactly the kind of control that has to exist *before* the change, because the page that needs it is a
cookie-authenticated admin page and a stolen `lr_session` already survives a password change (#276).

What each one is worth here, stated honestly rather than as a checklist:

* **`X-Content-Type-Options: nosniff`** — stops a browser guessing that a body it was served is
  executable. Free, and the one header that protects against content the router did not author: an
  engine's answer is relayed byte-for-byte (§7), so a body arriving from an upstream is a body this
  router's origin is now speaking for.
* **`Referrer-Policy: same-origin`** — the admin pages put ids in their paths (`/servers/7/edit`,
  `/models/{row_id}`), and model and server names are operator-authored. Without this, a link out of an
  admin page hands the fleet's internal names to whoever owns the target.
* **`X-Frame-Options: DENY`** — a second control behind `SameSite=lax`, and the one that is needed the
  moment anybody sets `SameSite=None` for an embedded-UI feature. It pairs with CSP
  `frame-ancestors 'none'`, which arrives with the policy itself in this ticket's later commit.
* **`Cache-Control: no-store`** — the dashboard carries the request log, so without this a proxy or a
  shared browser is allowed to keep it. Not applied under `/static`, where `style.css` and `ui.js` are
  meant to be cached and hold nothing about the deployment.

`server: uvicorn` is removed at the server rather than here — `serve()` passes `server_header=False`
(#281). It is only a version banner, but it is also the one header that says which software and release
to go hunting for.

The middleware is pure ASGI, for the same reason as `monitor/slow_log.py` (#221): a
`BaseHTTPMiddleware` re-frames streaming responses, and this has to sit on the SSE and realtime paths
without touching them. It is mounted outermost in `create_app()`, so it covers the pages, `/v1`, the
admin REST API, `/static`, the health endpoints, the docs pages and the error envelope — one place,
rather than a header per route that a new router can forget.

An existing header is never overwritten. The `/v1` relay is an allow-list (#267) that forwards only
`content-type` and `retry-after`, so today nothing else arrives here with a hardening header already
set; the rule is there so that a future relay decision cannot silently replace a control this module is
responsible for.
"""
from __future__ import annotations

from collections.abc import Callable, MutableMapping
from typing import Any

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]

# Every HTTP response, whatever it is.
BASE_HEADERS: tuple[tuple[str, str], ...] = (
    ("x-content-type-options", "nosniff"),
    ("referrer-policy", "same-origin"),
    ("x-frame-options", "DENY"),
)

# Everything the router answers about the deployment or a request. `/static` is the exception: those
# two assets are cacheable and describe nothing.
NO_STORE_HEADERS: tuple[tuple[str, str], ...] = (("cache-control", "no-store"),)
STATIC_PREFIX = "/static"


def required_headers(path: str) -> tuple[tuple[str, str], ...]:
    """The headers this path must carry — the single list the middleware, the tests and `secprobe` share."""
    if path.startswith(STATIC_PREFIX):
        return BASE_HEADERS
    return BASE_HEADERS + NO_STORE_HEADERS


class SecurityHeaders:
    """Pure ASGI middleware: adds the required headers to `http.response.start` on the way out.

    Skips websocket scopes (there is no response to decorate) and leaves a header that is already
    present alone, so a handler that sets one of these names deliberately keeps its own value.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Any, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        required = required_headers(scope.get("path", ""))

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                # ASGI header names arrive as bytes; comparing them against the str names below would
                # silently treat every header as absent and append a duplicate instead of leaving the
                # handler's value alone.
                existing = {name.decode("latin-1").lower()
                            for name, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (name.encode("latin-1"), value.encode("latin-1"))
                    for name, value in required if name not in existing
                ]
            await send(message)

        await self.app(scope, receive, send_wrapper)
