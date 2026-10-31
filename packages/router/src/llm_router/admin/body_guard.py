"""Request-body bounds for the admin surfaces (#258).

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

The bound is a constant rather than a setting (#258's decision): a fleet export is a few hundred KB and
the two forms carry a handful of fields, so 2 MiB is generous and a runtime knob would add a setting an
operator has no reason to touch. Checked against `Content-Length` before the body is buffered — the same
shape `_read_body` uses — because refusing before the read is the whole point. A body that announces
nothing (chunked transfer) is caught by the caller's post-read check where one is cheap; a browser
always sends `Content-Length`, so the ordinary case is covered by the announced check alone.
"""
from __future__ import annotations

from starlette.requests import Request

# Generous against a real fleet export (`GET /admin/api/v1/config` is a few hundred KB) and against the
# two admin forms, which post a handful of fields. Deliberately not a setting: nothing an operator
# would want to tune lives here.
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
