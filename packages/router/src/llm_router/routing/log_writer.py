"""Background RequestLog writer (§9, §5 step 9).

The hot path never blocks on a log write: completion enqueues a plain dict and a
background task bulk-inserts `RequestLog` rows every couple of seconds (and on
shutdown). Keeps the request path free of synchronous DB work (§2.3).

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
        try:
            await _drain_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("request_log_write_failed", error=str(exc))


async def flush_logs() -> None:
    """Best-effort final flush on shutdown."""
    try:
        await _drain_once()
    except Exception:  # pragma: no cover
        pass
