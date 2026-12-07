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

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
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
