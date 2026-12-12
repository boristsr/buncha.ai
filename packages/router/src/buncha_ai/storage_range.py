"""The range this deployment's storage can actually hold a number in.

SQLite's `INTEGER` is a signed 64-bit value, so `2**63 - 1` is the largest id any row here can have and
`-(2**63)` the smallest. A Python integer outside that range is a perfectly good integer as far as every
layer above the driver is concerned: FastAPI binds it to an `int` path parameter, Pydantic binds it to an
`int` body field, the handler runs — and the failure surfaces later, in the driver, as

    OverflowError: Python int too large to convert to SQLite INTEGER

which the door renders as `500 Internal Server Error` with no word about the value the caller sent. Two
tickets measured that, on the two doors a caller can reach it through: **#776** (an id in the path of
every admin route: 35 REST routes and 24 SSR ones) and **#778** (an integer in a body: 7 REST fields and
one form field).

Both doors refuse the value where it is parsed, and this module is the single place the ceiling is
written so they cannot drift. A row id is assigned by SQLite, so no real row can reach this limit and no
legitimate request is affected by naming it.

The bound is the storage's own range and nothing tighter. Values inside it that merely name no row —
`0`, `-1`, `999999` — stay what they have been since #133: `404 {"detail": "Server not found"}` on the
REST door, the page's own redirect-and-flash miss on the other. Refusing those would change documented
behaviour for no gain. A value that is storable but *nonsense* — a queue depth of ten trillion — is a
different kind of question, and answering it here would be deciding a policy inside a crash fix.
"""
from __future__ import annotations

#: The largest integer SQLite binds, and therefore the largest id a row can have.
SQLITE_INT_MAX = 2**63 - 1

#: The smallest one. The range is signed, so the crash had two ends and binding only the top half of it
#: would leave `-9223372036854775809` still reaching the driver (#776 measured both).
SQLITE_INT_MIN = -(2**63)

#: One sentence, for the places that explain the refusal to a human.
RANGE_HINT = f"outside {SQLITE_INT_MIN}…{SQLITE_INT_MAX}"
