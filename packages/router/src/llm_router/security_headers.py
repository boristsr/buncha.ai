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
  moment anybody sets `SameSite=None` for an embedded-UI feature. It pairs with the CSP
  `frame-ancestors 'none'` below, which is the half a modern browser actually reads.
* **`Cache-Control: no-store`** — the dashboard carries the request log, so without this a proxy or a
  shared browser is allowed to keep it. Not applied under `/static`, where `style.css` and the admin
  UI's scripts are meant to be cached and hold nothing about the deployment.
* **`Content-Security-Policy`** — `default-src 'self'`, `script-src 'self'`, no `'unsafe-inline'` for
  script. This is what turns #105's "there is no XSS sink today" into "a template change cannot invent
  one": script written into a response body, or fetched from a host the operator never published, does
  not run. It is affordable only because the preceding commit of this ticket moved every inline
  `<script>` and inline handler out of the templates — see `tests/test_no_inline_script.py` — and the
  two public docs pages are exempted rather than vendored, both decided on the ticket.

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

from collections.abc import Callable, Mapping, MutableMapping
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
# assets are cacheable and describe nothing.
NO_STORE_HEADERS: tuple[tuple[str, str], ...] = (("cache-control", "no-store"),)
STATIC_PREFIX = "/static"

# --------------------------------------------------------------------------- the policy (#281 commit 3)
CSP_HEADER = "content-security-policy"

# One list, because a directive added here is a directive `secprobe` demands on a live run and the tests
# assert it on every surface — the same one-owner rule the path battery uses (#195). What each line does:
#
#   default-src 'self'     every fetch type falls back to this origin, so nothing arrives from a CDN, an
#                          analytics host or a lookalike domain by accident.
#   script-src 'self'      the whole point, and the reason commit 2 existed: no `'unsafe-inline'`, so
#                          script written into a response body by a template bug, or smuggled in through
#                          an operator-authored server name, does not execute.
#   style-src … 'unsafe-inline'  deliberate and stated rather than accidental. Four templates put a
#                          `style="…"` on an element (analytics' bars, Settings' hidden reset form) and
#                          CSS cannot execute the way script does. This is what keeps them painted; it is
#                          not the policy apologising for a hole.
#   img-src 'self'         the router serves no third-party image and no `data:` URI; the graphs are
#                          inline SVG in the document, which is not a fetch at all.
#   connect-src 'self'     the admin UI's three fetches are its own endpoints — the dashboard tiles, the
#                          sharing picker's search, the roll-name dice — and realtime dials this origin.
#   frame-ancestors 'none' the CSP half of `X-Frame-Options: DENY` above.
#   base-uri 'none'        a `<base href>` cannot re-point the relative asset URLs the admin pages use.
#   object-src 'none'      no plugin object can be embedded on an authenticated page.
#   form-action 'self'     a form cannot be redirected to somebody else's collector.
#
# No `report-uri`: there is nothing to send violations to, and a policy that reports to a made-up URL is
# noise. `docs/security.md` says how an operator adds a collector in front of this.
_CSP_DIRECTIVES: tuple[tuple[str, str], ...] = (
    ("default-src", "'self'"),
    ("script-src", "'self'"),
    ("style-src", "'self' 'unsafe-inline'"),
    ("img-src", "'self'"),
    ("connect-src", "'self'"),
    ("frame-ancestors", "'none'"),
    ("base-uri", "'none'"),
    ("object-src", "'none'"),
    ("form-action", "'self'"),
)


def _csp(overrides: Mapping[str, str]) -> str:
    """The directive list with some of its sources replaced; the order stays `_CSP_DIRECTIVES`'."""
    return "; ".join(f"{name} {overrides.get(name, value)}" for name, value in _CSP_DIRECTIVES)


CSP_STRICT = _csp({})

# The only external origin the router grants, for the only two pages it does not author. Both docs pages
# are public by design — `/openapi.json` is public too — so they are exempted from the policy rather than
# forced through it. Vendoring the bundles would mean shipping a copy of somebody else's JavaScript and
# keeping it current, which is a bigger supply chain than the one this header exists to close.
DOCS_CDN = "https://cdn.jsdelivr.net"

# FastAPI's Swagger page loads its bundle and CSS from jsdelivr *and* ends with an inline
# `SwaggerUIBundle({…})` initialiser, so it needs `'unsafe-inline'` in script-src too.
CSP_SWAGGER = _csp({"script-src": f"'self' {DOCS_CDN} 'unsafe-inline'",
                    "style-src": f"'self' {DOCS_CDN} 'unsafe-inline'"})

# ReDoc needs jsdelivr and nothing else, because `main.py` registers it with `with_google_fonts=False` —
# that argument is what makes this exemption narrower than Swagger's. Its page carries no inline script,
# only an inline `<style>` for the body margin, which the strict `style-src` above already allows.
CSP_REDOC = _csp({"script-src": f"'self' {DOCS_CDN}"})

# The exempted paths, spelled out rather than matched by prefix. A prefix is what would go wrong here:
# the admin surface has a `/{path:path}` catch-all, so `/docsx` is a path the router *answers*, and a
# `startswith("/docs")` would hand `'unsafe-inline'` to whatever that catch-all serves. FastAPI
# registers exactly two Swagger routes — `/docs` and `/docs/oauth2-redirect`, the latter only because
# `swagger_ui_oauth2_redirect_url` defaults to it — and this app registers `/redoc` itself (#281, to drop
# the Google Fonts link), so those three are the whole exemption.
DOCS_PATH = "/docs"
DOCS_OAUTH2_REDIRECT_PATH = "/docs/oauth2-redirect"
REDOC_PATH = "/redoc"
EXEMPT_PATHS: frozenset[str] = frozenset({DOCS_PATH, DOCS_OAUTH2_REDIRECT_PATH, REDOC_PATH})


def csp_for(path: str) -> str:
    """The policy this path must carry: strict everywhere the router authors the page."""
    if path == REDOC_PATH:
        return CSP_REDOC
    if path in EXEMPT_PATHS:
        return CSP_SWAGGER
    return CSP_STRICT


def is_docs_page(path: str) -> bool:
    """Whether `csp_for` exempts this path — the same rule, asked as a yes/no.

    Derived from `csp_for` rather than matched again: two copies of the match is how an exemption drifts
    onto a page nobody meant to exempt. `tests/test_security_headers.py` asserts the exempted set against
    the app's actual route table, so a route added later cannot gain `'unsafe-inline'` by name alone.
    """
    return csp_for(path) != CSP_STRICT


def required_headers(path: str) -> tuple[tuple[str, str], ...]:
    """The headers this path must carry — the single list the middleware, the tests and `secprobe` share."""
    policy = ((CSP_HEADER, csp_for(path)),)
    if path.startswith(STATIC_PREFIX):
        return BASE_HEADERS + policy
    return BASE_HEADERS + policy + NO_STORE_HEADERS


def csp_absent(headers: Mapping[str, str]) -> bool:
    """Whether a response carries no policy at all — the only CSP question the deployment half asks.

    Presence, not the exact value, and that is a real distinction rather than a shortcut. Two policies are
    enforced as their **intersection**, so a front end that adds its own `Content-Security-Policy` beside
    the router's has hardened the response, not weakened it — and demanding the router's directive string
    from a live run would report that as a failure. A *replaced* policy cannot be told from an added one
    by the single value a probe reads, so the exact value is pinned against the app in
    `tests/test_security_headers.py`, where there is no proxy in the middle.
    """
    return headers.get(CSP_HEADER) is None


class SecurityHeaders:
    """Pure ASGI middleware: adds the required headers to `http.response.start` on the way out.

    Skips websocket scopes (there is no response to decorate) and leaves a header that is already
    present alone, so a handler that sets one of these names deliberately keeps its own value. The policy
    is chosen per path — `csp_for` — which is the only place the docs-page exemption lives.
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
