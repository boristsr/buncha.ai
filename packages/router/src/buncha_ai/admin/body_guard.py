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

#953 is the half of that sentence #600 left open: an exempt route is a route that answers a size
refusal in its own shape, and those routes decided it from `Content-Length` alone — a header a chunked
request does not send. `POST /settings`, `POST /model-params/{row_id}` and both config imports were
therefore readable in full by a body that announced nothing, and `/login`'s tighter 512 KB ceiling was
enforced only by Starlette's parser limits. The floor now reads every admin body, including the exempt
ones, and leaves what it measured on the scope; `body_too_large` is the helper those routes ask, so the
better sentence stays and the read stops being open-ended.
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
    """True when the request *announces* a body above ``limit``, from `Content-Length` alone.

    Header-only, so it is exact for a request that states its size and blind to one that does not.
    Routes ask :func:`body_too_large` instead; this stays separate because the floor refuses an
    announced body without reading it, and because this is what the answer falls back to when the floor
    did not run at all.
    """
    announced = request.headers.get("content-length")
    return bool(announced and announced.isdigit() and int(announced) > limit)


# What `AdminBodyFloor` leaves on the scope for the routes it reads (#953).
#
# `MEASURED_BYTES_SCOPE_KEY` is how many bytes of body this guard has actually seen, and
# `OVER_CEILING_SCOPE_KEY` says it stopped reading at `MAX_ADMIN_BODY_BYTES` without answering — which
# is the floor's job on a *self-guarded* path, where the route's own refusal is the better one and the
# bytes beyond the ceiling must still never be read. Together they make :func:`body_too_large` exact for
# a body that announced nothing, without changing any wording.
MEASURED_BYTES_SCOPE_KEY = "buncha_admin_body_bytes"
OVER_CEILING_SCOPE_KEY = "buncha_admin_body_over_ceiling"


def body_too_large(request: Request, limit: int = MAX_ADMIN_BODY_BYTES) -> bool:
    """True when this request's body is above ``limit`` — announced, or measured while reading.

    Every self-guarded route used this module's announced-only helper (#258), and that helper can see
    exactly one thing: a `Content-Length` header. A request with `Transfer-Encoding: chunked` announces
    nothing, so on `POST /settings`, `POST /model-params/{row_id}` and both config-import doors the
    check passed and `await request.form()` / `await request.body()` then read the whole thing — the
    review's M3. The floor was already the thing bounding a chunked body; what it lacked was a way to
    tell the route what it measured, so the route's own tighter ceiling and its own wording were left
    reading header-only guesses.

    With the floor's numbers on the scope the decision is exact either way: a body this guard read is
    judged by its real size, and a body the guard stopped at the ceiling is refused no matter which
    limit the route is asking about. When the floor did not run — a bare ASGI call in a test, or a
    deployment without it — this falls back to the announced header alone, which is what #258 did.
    """
    measured = request.scope.get(MEASURED_BYTES_SCOPE_KEY)
    if measured is None:
        return announced_body_too_large(request, limit)
    return bool(request.scope.get(OVER_CEILING_SCOPE_KEY)) or measured > limit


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
# Both halves are needed, and they bound different requests. `body_too_large` covers the ordinary case — a
# browser always sends `Content-Length`, and a body the floor has already read is judged by its measured
# size (#953) — and refuses before any byte of the parse happens. The explicit parser limits cover what
# neither can see on its own: a field longer than 64 KiB, a ninth field, or a file part. Measured on the
# pinned starlette 1.10.0, a chunked urlencoded body is bounded *only* by `max_fields` / `max_part_size`,
# and a breach of either arrives as `HTTPException(400)` raised inside `Request.form()` — which is why the
# read below is wrapped rather than preceded by a size check alone.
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
    if body_too_large(request, MAX_PUBLIC_FORM_BYTES):
        raise PublicFormTooLarge(f"body above {MAX_PUBLIC_FORM_BYTES}")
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
#   refusal would, and all of them are *tighter than or equal to* this floor. What #953 changed is that
#   the exemption was a skip: those routes decided their ceiling from `Content-Length`, a header a chunked
#   request does not send, so their own check was vacuous and Starlette buffered the whole body. The floor
#   now reads those requests too and leaves its measurement on the scope; it declines to *answer* on those
#   paths, which buys the better sentence and not an open-ended read.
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
    """Whether this request's body is one the floor has to read.

    Only methods that carry a body, and only on the admin surfaces: the proxy bounds itself at a larger
    ceiling, GET/HEAD/OPTIONS bodies are never read by these routes, and the non-`http` scopes are handled
    by the caller. A route that guards its own size is **not** excluded here (#953): what it was missing
    was not a refusal of its own, it was a measurement, and only reading produces one. It is excluded
    from answering instead, in :func:`_floor_answers`.
    """
    method = scope.get("method", "")
    if method not in BOUNDED_METHODS:
        return False
    return not scope.get("path", "").startswith(PROXY_PATH_PREFIX)


def _floor_answers(scope: Any) -> bool:
    """Whether the floor's own 413 is the answer for this path, rather than the route's (#600).

    The public forms answer with their 512 KB and no-files sentences, `POST /settings` and
    `POST /model-params/{row_id}` redirect back with a flash, and both config imports answer 413 with the
    import-specific detail. Those wordings tell the caller more than a generic refusal, each ceiling is
    tighter than or equal to this one, and the floor now supplies the byte count they check it against —
    so the exemption buys the better sentence without buying an unbounded read.
    """
    path = scope.get("path", "")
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

        answers = _floor_answers(scope)
        headers = dict(scope.get("headers") or [])
        announced = headers.get(b"content-length", b"").decode()
        announced_bytes = int(announced) if announced.isdigit() else 0
        over_ceiling = announced_bytes > MAX_ADMIN_BODY_BYTES

        chunks: list[bytes] = []
        total = 0
        truncated = False
        if over_ceiling:
            # The caller said how big the body is, so none of it is read: refusing on the announcement
            # is the cheaper answer for both halves, and the route behind a self-guarded path sees the
            # same number on the scope and answers in its own shape. A self-guarded route that has no
            # size check of its own then reads an empty body rather than the announced bytes — the
            # sentence is that route's business, the memory bound is this guard's.
            if answers:
                await _refuse(send, f"announced Content-Length above {MAX_ADMIN_BODY_BYTES}")
                return
            total = announced_bytes
        else:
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
                        # Nothing was announced, so this is the chunked case the announced check cannot
                        # see (#953). The bytes beyond the ceiling are never read: on a path where the
                        # floor answers, no handler runs; on a self-guarded path the route is told it
                        # went over and refuses with its own sentence, instead of Starlette buffering the
                        # whole document first.
                        over_ceiling = True
                        if answers:
                            await _refuse(
                                send, f"body passed {MAX_ADMIN_BODY_BYTES} without announcing a length")
                            return
                        break
                if not message.get("more_body", False):
                    break

        scope[MEASURED_BYTES_SCOPE_KEY] = total
        scope[OVER_CEILING_SCOPE_KEY] = over_ceiling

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
            if truncated:
                return {"type": "http.disconnect"}
            # The body is replayed and the caller never hung up, so what is left to learn is only whether
            # they still have. A route that streams its answer asks for exactly that — the MCP endpoint's
            # SSE response (#1160) listens on this channel and a fabricated disconnect here closed the
            # stream after the first byte, so the caller got headers and no answer. Forwarding the server's
            # own channel is what a route without this guard would see, which is the whole point of the
            # replay: the route must not be able to tell the two paths apart.
            return await receive()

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
