"""Cross-site refusal for cookie-authenticated admin API writes (#964).

`SameSite=Lax` is what the docs said protected `/admin/api/v1`: the session cookie is not sent on a
cross-site POST, so a foreign page cannot ride an administrator's session into a mutation. That is
the right default and it is not a guarantee. Lax is a *browser* rule, its POST half has a grace
window for a cookie set within the last two minutes in Chrome, and a cookie this router did not set
in this browser — or a client that is not a browser at all — can arrive with any Origin attached.
The REST surface also has no CSRF token field to compare, because a body is a document an agent
builds, not a form.

So the server answers the question itself, the way `AdminBodyFloor` (#600) answers the size
question: one place above every route on the surface, because per-route is exactly how the size gap
stayed open, and the admin API is declared in thirteen routers rather than one.

What is refused is a *mutating* request that would authenticate from the session cookie and carries
a signal that says it came from another site: `Sec-Fetch-Site: cross-site`, or an `Origin` whose
authority is neither this request's `Host` nor `BUNCHA_AI_PUBLIC_URL`, or — when no `Origin` is sent
at all, which older browsers and non-browser clients do — a `Referer` that names another site. A
request that carries no such signal is not refused, so curl, SDKs and scripted agents that reuse a
cookie keep working: the check fires on evidence, not on absence.

What is deliberately **not** refused: a request carrying a `Bearer` credential. An admin API token or
client key cannot be attached to a request by another site's page (CORS grants no credentials,
`docs/api.md` §9), so a bearer caller's `Origin` is nobody's business, and refusing one would break
the scripted clients this API exists for. And nothing on the `/admin` page surface moves: those forms
carry the double-submit token (§10.1 of `docs/security.md`), which is the stronger check for a form.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

from ..auth.sessions import SESSION_COOKIE
from ..config import get_settings

# The methods that can change state. `GET` and `HEAD` are left alone: a cross-site read is not what
# this guards, and the refusal would break nothing worth breaking.
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

ADMIN_API_PREFIX = "/admin/api/v1"

# One sentence for the caller, naming what to do rather than only what failed. An operator whose
# proxy rewrites `Host` is the realistic false positive, so that fix is in the same message.
REFUSAL = (
    "Cookie-authenticated writes to the admin API must come from this router's own origin: {reason}. "
    "A scripted or cross-origin client should authenticate with an admin API token (Authorization: "
    "Bearer), which this check leaves alone. If a reverse proxy in front of this router rewrites the "
    "Host header, set BUNCHA_AI_PUBLIC_URL to the address browsers use so the origin can be matched."
)


def _authority(value: str, *, scheme: str = "https") -> str | None:
    """The host and port a header names, folded so an `Origin` and a `Host` can be compared.

    `Origin` is `scheme://host[:port]`, `Host` is `host[:port]`. Default ports are dropped, because a
    browser writes `https://router.example` where a proxy passes `router.example:443`, and those are
    the same place. A value with no host at all — `null` from a sandboxed frame, or anything
    unparseable — is `None`, which the caller treats as *not this origin* rather than as unknown.

    Unparseable is a real category, not a hypothetical: `urlsplit` raises `ValueError` for a port that
    is not a number (`https://host:bad`) or out of range (`https://host:99999`), and for an unclosed
    IPv6 literal (`https://[::1`). Those reads happen on the way to a refusal, so an exception here is
    a `500` where the answer is `403` — the floor is a guard, and a caller that sends a malformed
    header gets the same refusal as one that sends a foreign one (#964's amendment).
    """
    value = value.strip().lower()
    if not value or value == "null":
        return None
    # `urlsplit("router.example:443")` reads `router.example` as a scheme, so a bare authority gets
    # the `//` it needs to be parsed as one.
    try:
        parts = urlsplit(value if "//" in value else f"//{value}")
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if not host:
        return None
    effective_scheme = parts.scheme or scheme
    if port is None:
        return host
    if port == (443 if effective_scheme == "https" else 80):
        return host
    return f"{host}:{port}"


def _has_session_cookie(headers: Headers) -> bool:
    """Whether this request carries the session cookie, without parsing the whole cookie jar.

    Absence matters: a request with no cookie authenticates with a bearer token or not at all, and a
    refusal would replace a `401` with a `403` for a caller who has nothing to do with this.
    """
    for cookie in headers.get("cookie", "").split(";"):
        name, _, _ = cookie.strip().partition("=")
        if name == SESSION_COOKIE:
            return True
    return False


def cross_site_write(scope: Any) -> str | None:
    """Why this admin-API mutation looks like it came from another site, or `None` if it does not.

    Pure header reading, so the middleware can answer before it touches the body and a test can ask
    the same question without a live app.
    """
    if scope["type"] != "http":
        return None
    if scope.get("method", "GET").upper() not in MUTATING_METHODS:
        return None
    path = scope.get("path", "")
    if not path.startswith(ADMIN_API_PREFIX):
        return None
    headers = Headers(scope=scope)
    if headers.get("authorization", "").strip().lower().startswith("bearer"):
        return None
    if not _has_session_cookie(headers):
        return None
    if headers.get("sec-fetch-site", "").strip().lower() == "cross-site":
        return "Sec-Fetch-Site says the request was made from another site"

    allowed: set[str] = set()
    host_header = headers.get("host", "")
    if host_header:
        allowed.add(_authority(host_header, scheme=scope.get("scheme", "http")))
    public_url = get_settings().public_url
    if public_url:
        allowed.add(_authority(public_url))
    allowed.discard(None)

    origin = headers.get("origin", "").strip()
    if origin:
        authority = _authority(origin)
        if authority is None or authority not in allowed:
            return f"the Origin header names {origin!r}, which is not this router"
        return None
    referer = headers.get("referer", "").strip()
    if referer:
        authority = _authority(referer)
        if authority is None or authority not in allowed:
            return f"the Referer header names {referer!r}, which is not this router"
    return None


class AdminOriginFloor:
    """Refuse a cross-site cookie mutation on any admin API route, before routing (#964).

    Pure ASGI, like `AdminBodyFloor` (#600), and mounted **above** it: a hostile request is refused
    without buffering its body, and its answer still leaves through the CORS, slow-response and
    hardening layers, so a refusal carries the same headers as any other admin response. The prefix
    is the whole scope — the admin API is declared in thirteen routers, and a check that had to be
    added to each one is the shape #600 names as the reason a gap stays open.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        reason = cross_site_write(scope)
        if reason is not None:
            await JSONResponse({"detail": REFUSAL.format(reason=reason)}, status_code=403)(
                scope, receive, send
            )
            return
        await self.app(scope, receive, send)
