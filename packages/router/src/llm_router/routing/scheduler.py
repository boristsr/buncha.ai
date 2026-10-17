"""Slot manager + priority queue + dispatcher (§6.2, §6.7).

Per-server admission: a request tries a non-blocking slot grab; if the server is at
`max_concurrent` it enqueues into a `heapq` keyed by `(rank, enqueue_time, seq)` and
awaits a slot future. When a slot frees, the dispatcher hands it out in two passes —
the server owner's queued requests first, then everyone else's. No preemption: an
active request is never terminated for a higher-priority arrival.

All state is in-memory (single-process v1 target — §2.3); the small interfaces here
are the swap point for a shared backend later.
"""
from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from dataclasses import dataclass, field

from ..config import get_settings
from ..models import Server
from ..proxy.errors import OpenAIAPIError

_seq = itertools.count()


@dataclass(order=True)
class QueueEntry:
    rank: int
    enqueue_time: float
    seq: int
    # Non-ordering payload (compare=False keeps the heap ordering on rank/time/seq).
    future: asyncio.Future[bool] = field(compare=False)
    user_id: int = field(compare=False, default=0)
    cancelled: bool = field(default=False, compare=False)


class ServerScheduler:
    def __init__(self, server_id: int, owner_id: int, max_concurrent: int) -> None:
        self.server_id = server_id
        self.owner_id = owner_id
        self.max_concurrent = max(1, max_concurrent)
        self.active = 0
        self.queued = 0
        self.owner_heap: list[QueueEntry] = []
        self.shared_heap: list[QueueEntry] = []
        self.closed = False

    def headroom(self) -> int:
        return max(0, self.max_concurrent - self.active)

    def queue_full(self) -> bool:
        settings = get_settings()
        return self.queued >= settings.queue_per_server_factor * self.max_concurrent

    def try_acquire(self) -> bool:
        """Non-blocking slot grab (§5 step 7). Returns True if a slot was taken."""
        if not self.closed and self.active < self.max_concurrent:
            self.active += 1
            return True
        return False

    def enqueue(self, entry: QueueEntry) -> None:
        heap = self.owner_heap if entry.user_id == self.owner_id else self.shared_heap
        heapq.heappush(heap, entry)
        self.queued += 1

    def release(self) -> None:
        """Release a held slot and immediately hand it to the next eligible waiter."""
        self.active = max(0, self.active - 1)
        self._dispatch_next()

    def _pop_next(self) -> QueueEntry | None:
        # Owner pass first, then shared pass (§6.2). Cancelled entries are skipped.
        while self.owner_heap:
            entry = heapq.heappop(self.owner_heap)
            if not entry.cancelled:
                return entry
        while self.shared_heap:
            entry = heapq.heappop(self.shared_heap)
            if not entry.cancelled:
                return entry
        return None

    def _dispatch_next(self) -> None:
        while self.active < self.max_concurrent:
            entry = self._pop_next()
            if entry is None:
                break
            self.active += 1
            self.queued -= 1
            if not entry.future.done():
                entry.future.set_result(True)
            break  # one freed slot → one grant

    def cancel_waiter(self, entry: QueueEntry) -> None:
        """A waiter timed out / disconnected: drop it from the queue accounting."""
        if not entry.cancelled:
            entry.cancelled = True
            self.queued = max(0, self.queued - 1)

    def fail_all(self, exc: BaseException) -> None:
        """Server went away: fail every queued waiter and stop admitting."""
        self.closed = True
        for heap in (self.owner_heap, self.shared_heap):
            for entry in heap:
                entry.cancelled = True
                if not entry.future.done():
                    entry.future.set_exception(exc)
            heap.clear()
        self.queued = 0


class SchedulerRegistry:
    def __init__(self) -> None:
        self._by_server: dict[int, ServerScheduler] = {}

    def get(self, server: Server) -> ServerScheduler:
        sched = self._by_server.get(server.id)
        if sched is None:
            sched = ServerScheduler(server.id, server.owner_id, server.max_concurrent)
            self._by_server[server.id] = sched
        else:
            sched.max_concurrent = max(1, server.max_concurrent)
            sched.owner_id = server.owner_id
            sched.closed = False  # server is live again
        return sched

    def peek(self, server_id: int) -> ServerScheduler | None:
        return self._by_server.get(server_id)

    def global_queued(self) -> int:
        return sum(s.queued for s in self._by_server.values())

    def fail_server(self, server_id: int, exc: BaseException) -> None:
        sched = self._by_server.get(server_id)
        if sched is not None:
            sched.fail_all(exc)

    def drop(self, server_id: int) -> None:
        self._by_server.pop(server_id, None)

    def clear(self) -> None:
        self._by_server.clear()


scheduler_registry = SchedulerRegistry()


class Slot:
    """A held slot that must be released exactly once (idempotent)."""

    __slots__ = ("_released", "_sched")

    def __init__(self, sched: ServerScheduler) -> None:
        self._sched = sched
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._sched.release()


async def acquire_slot(server: Server, user_id: int, rank: int) -> Slot:
    """Acquire a slot on `server`, queueing (priority-ordered) if it is saturated.

    Raises OpenAI-format 503 (queue full) or 504 (queue timeout) per §6.2.
    """
    settings = get_settings()
    sched = scheduler_registry.get(server)
    if sched.try_acquire():
        return Slot(sched)

    # Busy → enqueue, subject to per-server and global caps.
    if sched.queue_full() or scheduler_registry.global_queued() >= settings.queue_global_depth:
        raise OpenAIAPIError(
            503, "Server queue is full; try again shortly",
            "rate_limit_error", code="queue_full", headers={"retry-after": "1"},
        )

    loop = asyncio.get_running_loop()
    entry = QueueEntry(
        rank=rank, enqueue_time=time.monotonic(), seq=next(_seq),
        future=loop.create_future(), user_id=user_id,
    )
    sched.enqueue(entry)
    try:
        await asyncio.wait_for(entry.future, timeout=settings.queue_wait_timeout_s)
    except TimeoutError as exc:
        sched.cancel_waiter(entry)
        raise OpenAIAPIError(
            504, "Timed out waiting for a free slot", "server_error", code="queue_timeout"
        ) from exc
    except asyncio.CancelledError:
        sched.cancel_waiter(entry)
        raise
    except ConnectionError as exc:
        raise OpenAIAPIError(
            503, "Server became unavailable while queued", "server_error", code="server_offline"
        ) from exc
    return Slot(sched)
