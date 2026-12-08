"""Request-body bounds for the admin surfaces (#258, #600).

§7's `max_request_body_bytes` is enforced in `proxy/router.py:_read_body`, which is the only body read
on the inference path — every `/v1` door goes through it, including the Responses-API relay (#258) and
#208's tighter keyless ceiling. The admin surfaces read bodies through FastAPI/Starlette instead, and
until now none of them had a bound at all: `POST /admin/api/v1/config` pushed an unbounded document into
`yaml.safe_load` (where size costs CPU and memory), and `POST /settings` and `POST /model-params/{id}`
let Starlette buffer a form, including any file field, with no limit.

Those three sit behind a session, a CSRF token and — for the import — an admin, so the sender is an
account the router already trusts. This is resource hygiene, not an attack surface: the point is that a
bound belongs to the *surface*, not to one function, so the next admin route that reads a body cannot
silently skip it.

That rule is what #600 found unmet. Per-route is how the gap stayed open: of the roughly forty POST
routes `admin/web.py` declares, exactly three had a bound, and a route that declares its fields as
`Form(...)` parameters has them parsed by FastAPI *before* the handler runs — so no check inside a
handler, and no `Depends` callable, can sit above the read. The only place a bound can sit above every
route on a surface is the ASGI stack, which is where `AdminBodyFloor` lives. The per-route helpers below
stay: they are the tighter or better-worded refusal each of those routes already gives its caller, and
the floor leaves them alone.

The bounds are constants rather than settings (#258's decision): a fleet export is a few hundred KB and
the forms carry a handful of fields, so 2 MiB is generous and a runtime knob would add a setting an
operator has no reason to touch. Checked against `Content-Length` before the body is buffered — the same
shape `_read_body` uses — because refusing before the read is the whole point. A body that announces
nothing (chunked transfer) is caught by `AdminBodyFloor` while it is being read, which is the case
#258's per-route post-read check could only notice after the whole body was already resident.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request

from ..logging_config import get_logger

# Generous against a real fleet export (`GET /admin/api/v1/config` is a few hundred KB) and against the
# admin forms, which post a handful of fields. Deliberately not a setting: nothing an operator would want
# to tune lives here. It is also the ceiling the surface-wide floor (#600) answers with, so the number a
# refusal quotes is the number in this line.
MAX_ADMIN_BODY_BYTES = 2 * 1024 * 1024


def human_body_limit(limit: int) -> str:
    """The bound in the unit a reader reads it in, matching §7's message shape (#271's precedent)."""
    if limit >= 1024 * 1024:
        mb = limit / (1024 * 1024)
        return f"{mb:.0f} MB" if mb >= 1 else f"{mb:.1f} MB"
    return f"{limit / 1024:.0f} KB"


def announced_body_too_large(request: Request, limit: int = MAX_ADMIN_BODY_BYTES) -> bool:
    """True when the request announces a body above ``limit`` — decided *before* anything is read."""
    announced = request.headers.get("content-length")
    return bool(announced and announced.isdigit() and int(announced) > limit)


# --- public forms (#448) -----------------------------------------------------------------------
#
# The four routes an anonymous visitor may POST to — `/login`, `/signup`, `/logout`, `/locale` — are the
# admin surfaces where the sender is *not* an account the router already trusts, and they were the ones
# this module's first version left out. Left to the framework, a form post here is bounded only by
# Starlette's parser defaults, `max_fields=1000` by `max_part_size=1 MiB`, about 1 GB of peak resident memory
# per request (#448 measured 546 MB for one 500-field post on a 3.5 GB box), and the process that runs
# out is the one also carrying every inference stream. `max_size` on the urlencoded parser is
# `float("inf")` in `python-multipart` 0.0.34, so nothing bounds the total.
#
# The ceiling is the framework's own arithmetic, narrowed: 8 fields (the largest public form, sign-up,
# carries 5) at 64 KiB per field, and no file part at all. A real sign-in post is ~150 bytes, so nothing
# a browser does is affected; a password longer than 64 KiB is not a user. Against the default this is
# about 2,000 times tighter.
#
# Both halves are needed, and they bound different requests. `announced_body_too_large` covers the
# ordinary case — a browser always sends `Content-Length` — and refuses before any byte is read. The
# explicit parser limits cover the case the announced check cannot see: a chunked body announcing
# nothing. Measured on the pinned starlette 1.10.0, a chunked urlencoded body is bounded *only* by
# `max_fields` / `max_part_size`, and a breach of either arrives as `HTTPException(400)` raised inside
# `Request.form()` — which is why the read below is wrapped rather than preceded by a header check alone.
MAX_PUBLIC_FORM_FIELDS = 8
MAX_PUBLIC_FORM_FIELD_BYTES = 64 * 1024
MAX_PUBLIC_FORM_FILES = 0
MAX_PUBLIC_FORM_BYTES = MAX_PUBLIC_FORM_FIELDS * MAX_PUBLIC_FORM_FIELD_BYTES

PUBLIC_FORM_LIMIT_MESSAGE = f"Submission exceeds the {human_body_limit(MAX_PUBLIC_FORM_BYTES)} form limit."
PUBLIC_FORM_NO_FILES_MESSAGE = "This form accepts no files."


class PublicFormTooLarge(Exception):
    """A public form submission is over this surface's bound (#448).

    One wording per kind of breach, so the two paths that can produce it — the announced header, and a
    parser limit hit mid-read — cannot answer a size problem and a file problem with the same sentence.
    ``detail`` keeps which limit fired, for a log line rather than for the page.
    """

    def __init__(self, detail: str) -> None:
        self.detail = detail
        self.message = (PUBLIC_FORM_NO_FILES_MESSAGE if detail.startswith("Too many files")
                        else PUBLIC_FORM_LIMIT_MESSAGE)
        super().__init__(self.message)


async def read_public_form(request: Request) -> FormData:
    """Read a public form body under this surface's bound, refusing an oversized one (#448).

    The bound has to be *ahead of* the parse, which is why these routes cannot declare `Form(...)`
    parameters: a declared parameter makes FastAPI buffer the body before the handler runs, so a check in
    the handler would sit below the thing it bounds. That is the same reason `POST /settings` reads its
    own form (#258), and the reason both are written this way here.
    """
    if announced_body_too_large(request, MAX_PUBLIC_FORM_BYTES):
        raise PublicFormTooLarge(f"announced Content-Length above {MAX_PUBLIC_FORM_BYTES}")
    try:
        return await request.form(
            max_files=MAX_PUBLIC_FORM_FILES,
            max_fields=MAX_PUBLIC_FORM_FIELDS,
            max_part_size=MAX_PUBLIC_FORM_FIELD_BYTES,
        )
    except HTTPException as exc:
        # Starlette converts a parser-limit breach into `HTTPException(400)` inside `Request.form()`
        # (`requests.py:295`, `requests.py:309`). It is the only `HTTPException` this call raises, so the
        # handler sees one refusal shape instead of a bare 400 with the parser's own wording.
        raise PublicFormTooLarge(str(exc.detail)) from exc


# --- the surface-wide floor (#600) -------------------------------------------------------------
#
# `AdminBodyFloor` bounds every body the admin surfaces accept — the SSR pages and the admin REST API
# alike, form or JSON — before anything parses it. Three facts make it the right shape for the gap #600
# describes:
#
# * **Peak memory is the ceiling, not the payload.** The guard reads at most `MAX_ADMIN_BODY_BYTES` plus
#   one chunk and then answers; it never hands the router a body it has not bounded. That replaces the
#   framework default (#448 measured 546 MB resident for one 500-field post on a 3.5 GB box) with a fixed
#   2 MB ceiling per in-flight admin write, and it bounds a chunked body *during* the read, where the
#   per-route post-read check #258 used could only notice after the whole body was already resident.
# * **The inference surface is not this guard's subject.** §7's `max_request_body_bytes` (64 MB default)
#   is enforced in `proxy/router.py:_read_body` for every `/v1` door, and buffering a prompt there to
#   measure it would cost exactly what that ceiling exists to allow. `/v1` is skipped, and so is the
#   realtime WebSocket path, which is not an `http` scope at all.
# * **A route that already answers a size refusal in its own surface's shape keeps doing it.** The public
#   forms answer with the 512 KB sentence and the no-files sentence (#448), `POST /settings` and
#   `POST /model-params/{row_id}` redirect back with a flash (#258), and both config imports answer 413
#   with the import-specific detail (#258, #336). Those wordings tell the caller more than a generic
#   refusal would, and all of them are *tighter than or equal to* this floor, so leaving them out of it
#   costs nothing: a route that ever loses its own guard is still bounded here at the same ceiling.
BOUNDED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
PROXY_PATH_PREFIX = "/v1"
SELF_GUARDED_PATHS = frozenset({"/login", "/logout", "/locale", "/signup", "/settings"})
SELF_GUARDED_PREFIXES = ("/admin/api/v1/config",)
# The guarded web route is exactly `POST /model-params/{row_id}`; its siblings `/copy` and `/apply` declare
# `Form(...)` parameters and have no guard of their own, so the exemption has to name one segment, not the
# whole prefix.
SELF_GUARDED_ONE_SEGMENT_PREFIXES = ("/model-params/",)

ADMIN_BODY_FLOOR_MESSAGE = (
    f"Request body exceeds the {human_body_limit(MAX_ADMIN_BODY_BYTES)} limit for this surface."
)


def _bounded(scope: Any) -> bool:
    """Whether this request is one the floor has to bound.

    Only methods that carry a body, and only on the admin surfaces: the proxy bounds itself at a larger
    ceiling, GET/HEAD/OPTIONS bodies are never read by these routes, and the non-`http` scopes are handled
    by the caller.
    """
    method = scope.get("method", "")
    if method not in BOUNDED_METHODS:
        return False
    path = scope.get("path", "")
    if path.startswith(PROXY_PATH_PREFIX):
        return False
    if path in SELF_GUARDED_PATHS or path.startswith(SELF_GUARDED_PREFIXES):
        return False
    for prefix in SELF_GUARDED_ONE_SEGMENT_PREFIXES:
        if path.startswith(prefix) and "/" not in path.removeprefix(prefix).strip("/"):
            return False
    return True


class AdminBodyFloor:
    """Bound every admin-surface body before FastAPI parses it (#600).

    Pure ASGI, deliberately not `BaseHTTPMiddleware`: a `BaseHTTPMiddleware` re-frames the receive channel
    and the response body, and this guard's whole point is to read *exactly* the bytes a request announces
    and no more. The body is buffered here — up to the ceiling — and then replayed to the route as the
    message sequence the server sent, which is what lets the refusal land before a single field is parsed.
    That replay is also why the empty-body and truncated-body cases are spelled out below: a route with
    required `Form(...)` fields must still see missing fields (422), and an aborted upload must still look
    aborted, or the guard would change the answers it exists only to make bounded.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Callable) -> None:
        if scope["type"] != "http" or not _bounded(scope):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        announced = headers.get(b"content-length", b"").decode()
        if announced.isdigit() and int(announced) > MAX_ADMIN_BODY_BYTES:
            await _refuse(send, f"announced Content-Length above {MAX_ADMIN_BODY_BYTES}")
            return

        chunks: list[bytes] = []
        total = 0
        truncated = False
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                truncated = True  # the sender hung up mid-body: pass that on rather than hiding it
                break
            body = message.get("body", b"")
            if body:
                chunks.append(body)
                total += len(body)
                if total > MAX_ADMIN_BODY_BYTES:
                    # Nothing was announced, so this is the chunked case the announced check cannot see.
                    # The bytes beyond the ceiling are never read, and no handler runs.
                    await _refuse(
                        send, f"body passed {MAX_ADMIN_BODY_BYTES} without announcing a length")
                    return
            if not message.get("more_body", False):
                break

        index = 0

        async def replay_receive() -> Any:
            """Hand the route back the body this guard already read, in the shape it expects."""
            nonlocal index
            if index < len(chunks):
                body = chunks[index]
                index += 1
                return {"type": "http.request", "body": body,
                        "more_body": index < len(chunks) or truncated}
            if index == 0 and not truncated:
                # A request with no body at all: the server's own end-of-body message, not a disconnect.
                # Handing back a disconnect here would turn "you posted an empty form" (422 on a route with
                # required fields) into a transport error, which is not this guard's business.
                index = 1
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        await self.app(scope, replay_receive, send)


async def _refuse(send: Callable, reason: str) -> None:
    """The floor's answer: 413 in the admin API's own envelope shape (`{"detail": ...}`), nothing read."""
    payload = ADMIN_BODY_FLOOR_MESSAGE.encode()
    await send({
        "type": "http.response.start",
        "status": 413,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": payload})
    get_logger("admin").warning(
        "admin_body_floor_refusal", reason=reason, limit_bytes=MAX_ADMIN_BODY_BYTES)
