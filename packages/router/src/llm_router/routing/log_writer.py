"""Background database writer (§9, §5 step 9).

The hot path never blocks on a write: completion enqueues a plain dict, and a single background
task performs the queued writes every couple of seconds (and on shutdown). Keeps the request path
free of synchronous DB work (§2.3).

That task now writes **two** tables. Request-log rows are appended, so they queue as a list; pin
rows are keyed upserts, so they queue as a dict in `routing/pins.py` and the task calls
`pin_table.flush_pending()` on the same tick (#396). What matters for both is that they share one
writer: a file-backed SQLite deployment has a single write slot, and a second writer opened inside
a request — which is what the pin persist used to be, on 1.2 % of completed dispatches — contends
with the request's own still-open session and loses.

`ts` semantics (#155): the request path stamps `ts` into the row dict when the request
finishes (and refusals stamp at the refusal, #133), so a row's `ts` is its real
completion/refusal time — a bulk flush up to ~2 s later must not shift the timeline or
share one stamp across a batch. `RequestLog.ts`'s column default only backstops rows
that arrive without a stamp.
"""
from __future__ import annotations

import asyncio

from ..db import get_session_factory
from ..logging_config import get_logger
from ..models import RequestLog
from .pins import pin_table

_queue: asyncio.Queue[dict] | None = None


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
    while not _queue.empty() and len(batch) < 500:
        batch.append(_queue.get_nowait())
    if not batch:
        return 0
    factory = get_session_factory()
    async with factory() as session:
        for row in batch:
            session.add(RequestLog(**row))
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
