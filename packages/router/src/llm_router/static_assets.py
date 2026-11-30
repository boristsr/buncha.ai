"""Cache lifetime for the bytes under `/static` (#482): what a browser may keep, and for how long.

`main.py` mounts the assets with a bare `StaticFiles`, and Starlette's version answers with `ETag` and
`Last-Modified` and no `Cache-Control` at all. For `style.css` and the JS bundles that is the right default
rather than a gap: those files change **under their own names** on every upgrade, so a browser has to ask
before it reuses them — which is also what makes an in-place CSS edit on a running instance visible, the same
live-serving behaviour that made #380's template edit take the panel down.

The font is the one asset for which that default is not free. Measured in the package today:
`AlloVariable.woff2` is 709 KB and the four drawn obliques are 57–67 KB each — about a megabyte of faces,
which is the largest thing this app serves by a factor of thirty. `If-None-Match` means the body is not
resent, but the round trip still sits on the critical path of the first paint after any cache pressure, and
a router panel reached over a link slow enough to matter is exactly the case `font-display: swap` in
`style.css` was added for.

So the decision is per asset, not per mount, and the ruling on the ticket is the shape:

* **font bytes: `max-age=31536000, immutable`** — a year, and the browser does not ask;
* **everything else under `/static`: no `Cache-Control`, so it revalidates as it does today.**

`immutable` is only ever correct for bytes that cannot change under a known name, so this carries one rule
for whoever vendors the next face: **a font swap lands a new filename.** The name `style.css` points at is
the name browsers were told to hold for a year, so replacing the bytes of `AlloVariable.woff2` in place is the
one way to strand a panel on the old face with nothing on the page to show it. `tests/test_ui_typeface.py`
pins the vendored set by name and asserts this header on it.

That is also why the rule is written by **suffix** and not by directory: `OFL.txt` and `README.md` sit beside
the faces — the licence OFL 1.1 requires to travel with them, and the provenance note that says where the
bytes came from — and both are text a maintainer corrects in place, so they keep revalidating.

`SecurityHeaders` (#281) sits outside this mount, and two of its properties are what make a single header
here safe: its `no-store` policy already exempts `/static` (`required_headers`), and it never overwrites a
header that is already present. So the one line this module writes is the only `Cache-Control` a static asset
gets — no second value for the browser to choose between.
"""
from __future__ import annotations

from pathlib import Path

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

# The extensions that are a typeface rather than code the browser executes. A set of suffixes rather than
# the `fonts/` directory, so a face vendored somewhere else is still treated as a face and the licence text
# beside these ones is not.
FONT_SUFFIXES: frozenset[str] = frozenset({".woff2", ".woff", ".otf", ".ttf"})

# One year, and `immutable`: the browser may serve these bytes without asking. Correct only under the
# filename rule in the module docstring.
IMMUTABLE_CACHE = "max-age=31536000, immutable"


class AssetFiles(StaticFiles):
    """`StaticFiles` that also says how long each of its files may be kept.

    `get_response` is the override point because that is where Starlette has already resolved and checked
    the path and built the `FileResponse` — including the 304 it returns when `If-None-Match` matches, which
    is the response a warm cache actually sees, and the one a missing `Cache-Control` would leave ambiguous.
    A refusal (404, 401 on a traversal, 405 on a POST) raises out of `get_response` before this point and so
    gets no caching instruction, which is what a refusal should do.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if Path(path).suffix.lower() in FONT_SUFFIXES:
            response.headers["cache-control"] = IMMUTABLE_CACHE
        return response
