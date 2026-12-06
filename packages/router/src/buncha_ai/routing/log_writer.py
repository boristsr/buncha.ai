"""Background database writer (§9, §5 step 9).

The hot path never blocks on a write: completion enqueues a plain dict, and a single background
task performs the queued writes every couple of seconds (and on shutdown). Keeps the request path
free of synchronous DB work (§2.3).

That task writes **two** tables. Request-log rows are appended, so they queue as a list; pin
rows are keyed upserts, so they queue as a dict in `routing/pins.py` and the task calls
`pin_table.flush_pending()` on the same tick (#396). What matters for both is that they share one
writer: a file-backed SQLite deployment has a single write slot, and a second writer opened inside
a request — which is what the pin persist used to be, on 1.2 % of completed dispatches — contends
with the request's own still-open session and loses.

**Request-log rows are inserted as data, not as objects (#395).** The writer used to build one
`RequestLog` per row just to insert it, which py-spy measured at 3.5 % of the router's CPU —
pydantic validating a 47-field model for a row nothing in the request path will ever read back.
Rows now go out as parameter sets on one compiled `INSERT`. Two measured traps come with that,
both of which `_row_params` exists to close, so the loop below is not a place to simplify:

* **Uniform keys are a correctness requirement, not a style one.** `executemany` compiles the
  statement from the *first* parameter set and silently drops columns that set did not name. The
  five enqueue sites carry different fields — a refusal names `admission_note`, a served row does
  not — so a batch that let the first row decide the shape would lose whole columns of Analytics
  without an error. `_row_params` projects every row onto the model's own column list.
* **One giant multi-row `INSERT ... VALUES` is slower, not faster.** 500 rows × 47 columns is
  23,500 bind parameters, and on this SQLite build it measured 204 ms against the ORM's 104 ms;
  one statement per row inside a single transaction measured 11 ms. So the shape is one
  transaction, one statement, many parameter sets.

`ts` semantics (#155): the request path stamps `ts` into the row dict when the request
finishes (and refusals stamp at the refusal, #133), so a row's `ts` is its real
completion/refusal time — a bulk flush up to ~2 s later must not shift the timeline or
share one stamp across a batch. `RequestLog.ts`'s column default only backstops rows
that arrive without a stamp — and since nothing validates the dict any more, that backstop is
now the writer's column default rather than a pydantic field default.
"""
from __future__ import annotations

import asyncio
from typing import Any

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import RequestLog
from .pins import pin_table

_queue: asyncio.Queue[dict] | None = None

# One compiled INSERT for every batch: the statement is the same, only the parameters change.
# `id` is absent — SQLite assigns it — and `ts`/`streamed` keep their column defaults, which
# `_row_params` applies itself because `executemany` only consults a default for a key the
# parameter set left out entirely, and the projection below never leaves one out.
_INSERT = RequestLog.__table__.insert()
_COLUMNS = [c.name for c in RequestLog.__table__.columns if c.name != "id"]
# The default a row gets for a column it did not name. Read from the *model's* fields, not the
# table's columns: SQLModel stores a column default as a context-taking callable (`utcnow(ctx)`),
# which only the ORM's own default machinery can call, and the writer is deliberately outside it.
# pydantic's field metadata is the same source the old `RequestLog(**row)` path drew its defaults
# from, so a column added later with a default keeps getting one here automatically.
_DEFAULTS: dict[str, Any] = {
    name: (field.default_factory if field.default_factory is not None else field.default)
    for name, field in RequestLog.model_fields.items()
    if name != "id" and (field.default is not None or field.default_factory is not None)
}
_CHUNK = 500


def _row_params(row: dict) -> dict:
    """Project an enqueued row onto the table's columns.

    The row dicts from the five enqueue sites do not carry the same fields: a refusal names
    `admission_note` and the shadow verdicts, a served row names `gap_reason`, a pre-warm row names
    neither. `executemany` compiles its statement from the first parameter set and **silently
    discards columns that set did not name**, so passing the dicts through would drop whole
    Analytics columns depending on which request happened to be queued first. Everything is
    written against one fixed shape instead.
    """
    return {name: (row[name] if name in row else _default(name)) for name in _COLUMNS}


def _default(name: str) -> Any:
    default = _DEFAULTS.get(name)
    if default is None:
        return None
    return default() if callable(default) else default


def init_log_queue() -> None:
    """Create a fresh queue for the current event loop (called at startup)."""
    global _queue
    _queue = asyncio.Queue()


def enqueue_log(row: dict) -> None:
    if _queue is None:
        return
    try:
        _queue.put_nowait(row)
    except Exception:  # pragma: no cover - logging must never break a request
        pass


async def _drain_once() -> int:
    if _queue is None or _queue.empty():
        return 0
    batch: list[dict] = []
    while not _queue.empty() and len(batch) < _CHUNK:
        batch.append(_queue.get_nowait())
    if not batch:
        return 0
    factory = get_session_factory()
    async with factory() as session:
        # One transaction, one statement, one parameter set per row. Not one `INSERT ... VALUES`
        # carrying the whole batch: at 47 columns that is 23,500 bind parameters for 500 rows,
        # which measured twice as slow as this.
        await session.exec(_INSERT, params=[_row_params(row) for row in batch])
        await session.commit()
    return len(batch)


async def log_writer_loop(interval_s: float = 2.0) -> None:
    log = get_logger("log_writer")
    while True:
        await asyncio.sleep(interval_s)
        # Each table gets its own try: a database that refused the request-log batch must not
        # also cost the pins their tick, and the reverse (#396).
        try:
            await _drain_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("request_log_write_failed", error=str(exc))
        try:
            await pin_table.flush_pending()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("pin_write_failed", error=str(exc))


async def flush_logs() -> None:
    """Best-effort final flush of queued request-log rows on shutdown."""
    try:
        await _drain_once()
    except Exception:  # pragma: no cover
        pass


async def flush_pins() -> None:
    """Best-effort final flush of queued pin rows on shutdown (#396).

    `pin_table.flush_pending` already re-queues a batch the database refused and logs it, so this
    only needs to not raise: shutdown must still reach `dispose_engine` with the engine alive to
    write the pins a batch of requests recorded in its last seconds.
    """
    try:
        await pin_table.flush_pending()
    except Exception:  # pragma: no cover
        pass
