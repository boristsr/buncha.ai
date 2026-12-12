"""The id shape every `{id}` route on the admin API takes (#776).

SQLite's `INTEGER` is a signed 64-bit value. FastAPI happily binds `9999999999999999999999` to an `int`
path parameter — it is a perfectly good Python integer — and the failure comes later, inside the
handler, when the driver tries to put it in a SQL statement:

    OverflowError: Python int too large to convert to SQLite INTEGER

which the door renders as `500 Internal Server Error`. The route already knows how to answer an id that
names no row (`404 {"detail": "Server not found"}`, or the page's redirect-and-flash since #229); an id
outside the storage's range is the same fact stated further out — **no row can have it** — so it is
refused where it is parsed instead of crashing where it is used.

The bound is the storage's own range, and nothing wider. `0` and `-1` are storable integers that name
no row, and both doors already answer them as misses (`404 {"detail": "Server not found"}`), so moving
those to a framework refusal would change behaviour this API has documented since #133 for no gain.
`9223372036854775808` is not storable, so it gets the door's malformed-parameter answer — JSON 422, the
same shape `/servers/banana` already gets — and so does `-9223372036854775809`.

A row id is assigned by SQLite, so a real row can never reach this ceiling: no legitimate request is
affected by naming it.

Both doors use it. The SSR routes do too, because the alternative for them was the crash, and a
framework refusal is what those routes already answer for `banana` — `GET /servers/0x1/edits` is a page
of JSON today. #771's fuller rule, that a browser gets the page with the route's own "not found" flash
instead of that JSON, needs the id read in each handler and is tracked separately; naming the ceiling
here does not pretend otherwise.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import Path

#: The widest value SQLite binds, in each direction: its `INTEGER` is a signed 64-bit value, and a
#: magnitude beyond it is what raises `OverflowError` in the driver.
SQLITE_INT_MAX = 2**63 - 1
SQLITE_INT_MIN = -(2**63)

RowId = Annotated[
    int,
    Path(ge=SQLITE_INT_MIN, le=SQLITE_INT_MAX,
         description=f"A row id. Outside {SQLITE_INT_MIN}…{SQLITE_INT_MAX} no row can exist, "
                     "and the value is refused."),
]
