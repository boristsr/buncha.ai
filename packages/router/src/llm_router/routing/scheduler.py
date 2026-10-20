"""Slot manager + priority queue + dispatcher (§6.2, §6.7).

Per-server admission: a request tries a non-blocking slot grab; if the server is at
`max_concurrent` it enqueues into a `heapq` keyed by `(rank, enqueue_time, seq)` and
awaits a slot future. When a slot frees, the dispatcher hands it out in two passes —
the server owner's queued requests first, then everyone else's. No preemption: an
active request is never terminated for a higher-priority arrival.

Single-model mode (#98): a server flagged `single_model_mode` may only run concurrent
requests that all target the SAME model (engines that keep one model resident churn —
and can kill in-flight requests — when models interleave). While model X is being
served, requests for X are admitted ahead of queued other-model requests (batch
affinity: same-model arrivals "skip" the deferred ones); a request for a different
model is deferred — even when slots are free — until X's in-flight requests have all
drained. When the server goes fully idle the next admission is the best-ranked waiter
across every model (the router's request-order priority: owner pass, then
`(rank, enqueue_time, seq)`), so deferral never reorders the priority queue.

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
    # Engine model id this waiter targets ("" = model-agnostic: capability endpoints,
    # pre-#98 callers). Only consulted by single-model servers' affinity logic.
    model: str = field(compare=False, default="")


class ServerScheduler:
    def __init__(
        self, server_id: int, owner_id: int, max_concurrent: int,
        single_model_mode: bool = False,
    ) -> None:
        self.server_id = server_id
        self.owner_id = owner_id
        self.max_concurrent = max(1, max_concurrent)
        self.active = 0
        self.queued = 0
        self.owner_heap: list[QueueEntry] = []
        self.shared_heap: list[QueueEntry] = []
        self.closed = False
        # Single-model admission state (#98): in-flight requests counted per model, and
        # the model the dispatcher is currently batching (None when idle). A server whose
        # flag flips mid-batch keeps its in-flight models tracked, so the gate is honored
        # from the moment the flag is set.
        self.single_model_mode = single_model_mode
        self.active_by_model: dict[str, int] = {}
        self.current_model: str | None = None
        # Warm-handoff guard (#103): models with an internal warm-up probe in flight. While a
        # model is probing, no slot — even a free one — may be granted to a request for it:
        # the engine is mid-load, and a real request landing in that window is refused.
        self.probing: set[str] = set()

    def headroom(self, model: str | None = None) -> int:
        free = max(0, self.max_concurrent - self.active)
        if (
            model is not None and self.single_model_mode
            and self.active_by_model and model not in self.active_by_model
        ):
            return 0  # busy on another model: this request can only wait for the drain
        return free

    def queue_full(self) -> bool:
        settings = get_settings()
        return self.queued >= settings.queue_per_server_factor * self.max_concurrent

    def _model_gate_closed(self, model: str) -> bool:
        """#98: a single-model server busy on some model admits only that model's requests."""
        return bool(self.active_by_model) and model not in self.active_by_model

    def _occupy(self, model: str) -> None:
        self.active += 1
        self.active_by_model[model] = self.active_by_model.get(model, 0) + 1
        self.current_model = model

    def try_acquire(self, model: str = "") -> bool:
        """Non-blocking slot grab (§5 step 7). Returns True if a slot was taken.

        A single-model server rejects a different-model grab even when slots are free:
        that request must wait for the current model's batch to drain (#98). A model
        with a warm-up probe in flight is also rejected (#103): the probe itself is
        the request that triggers the engine-side load.
        """
        if self.closed or self.active >= self.max_concurrent:
            return False
        if model in self.probing:
            return False
        if self.single_model_mode and self._model_gate_closed(model):
            return False
        self._occupy(model)
        return True

    def begin_probe(self, model: str) -> None:
        """Mark `model` as warming: grants for it are blocked until end_probe (#103)."""
        self.probing.add(model)

    def end_probe(self, model: str) -> None:
        self.probing.discard(model)
        # Waiters held out of the swap window can go now if the engine warmed up.
        self._dispatch_next()

    def enqueue(self, entry: QueueEntry) -> None:
        heap = self.owner_heap if entry.user_id == self.owner_id else self.shared_heap
        heapq.heappush(heap, entry)
        self.queued += 1
        # A single-model deferral can queue while slots are free; if the server drained
        # (or was idle) between the failed grab and this enqueue, hand out immediately.
        # A normal enqueue only happens at `active == max_concurrent`, so this is a no-op
        # there — and the guard keeps a closed scheduler from granting anything.
        if not self.closed:
            self._dispatch_next()

    def release(self, model: str = "") -> None:
        """Release a held slot and immediately hand it to the next eligible waiter."""
        self.active = max(0, self.active - 1)
        left = self.active_by_model.get(model, 0) - 1
        if left > 0:
            self.active_by_model[model] = left
        else:
            self.active_by_model.pop(model, None)
        if self.current_model not in self.active_by_model:
            self.current_model = next(iter(self.active_by_model), None)
        self._dispatch_next()

    def _pop_next(self, exclude: set[str] | None = None) -> QueueEntry | None:
        # Owner pass first, then shared pass (§6.2). Cancelled entries are skipped.
        # `exclude` (probing models, #103) parks matching entries in a stash and re-pushes
        # them, exactly like _pop_for_model's affinity rescan.
        stashed: list[tuple[list[QueueEntry], QueueEntry]] = []
        found: QueueEntry | None = None
        for heap in (self.owner_heap, self.shared_heap):
            while heap:
                entry = heapq.heappop(heap)
                if entry.cancelled:
                    continue
                if exclude and entry.model in exclude:
                    stashed.append((heap, entry))
                    continue
                found = entry
                break
            if found is not None:
                break
        for heap, entry in stashed:
            heapq.heappush(heap, entry)
        return found

    def _pop_for_model(self, model: str) -> QueueEntry | None:
        """Owner→shared passes restricted to waiters targeting `model` (#98 affinity).

        The heaps are globally ordered by (rank, time, seq); non-matching entries are
        drained into a stash and re-pushed to their own heap, so ordering and the two
        passes are preserved. Queues are bounded (queue_per_server_factor ×
        max_concurrent), so the rescan is cheap."""
        stashed: list[tuple[list[QueueEntry], QueueEntry]] = []
        found: QueueEntry | None = None
        for heap in (self.owner_heap, self.shared_heap):
            while heap:
                entry = heapq.heappop(heap)
                if entry.cancelled:
                    continue
                if entry.model == model:
                    found = entry
                    break
                stashed.append((heap, entry))
            if found is not None:
                break
        for heap, entry in stashed:
            heapq.heappush(heap, entry)
        return found

    def _active_model_order(self) -> list[str]:
        # Batch the model just served first, then any other in-flight models (only
        # reachable when the flag was enabled mid-batch).
        order: list[str] = []
        if self.current_model is not None and self.current_model in self.active_by_model:
            order.append(self.current_model)
        order.extend(m for m in self.active_by_model if m != self.current_model)
        return order

    def _dispatch_next(self) -> None:
        if self.closed:
            return
        while self.active < self.max_concurrent:
            entry: QueueEntry | None = None
            if self.single_model_mode and self.active_by_model:
                # Busy: freed slots go only to waiters for an in-flight model. Other-model
                # waiters stay queued until that model has fully drained (#98). A model with
                # a warm probe in flight is skipped too — the engine is mid-load (#103).
                for model in self._active_model_order():
                    if model in self.probing:
                        continue
                    entry = self._pop_for_model(model)
                    if entry is not None:
                        break
            else:
                # Idle (or multi-model mode): the best-ranked waiter across all models —
                # the router's request-order priority, exactly as before (§6.2).
                entry = self._pop_next(exclude=self.probing or None)
            if entry is None:
                break
            self._occupy(entry.model)
            self.queued -= 1
            if not entry.future.done():
                entry.future.set_result(True)
            # One release normally frees exactly one slot, so the loop guard ends the
            # dispatch there. A single-model server that just drained can grant several
            # same-model waiters at once — they must run concurrently, not one per release.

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
        self.active_by_model.clear()
        self.current_model = None
        self.probing.clear()


class SchedulerRegistry:
    def __init__(self) -> None:
        self._by_server: dict[int, ServerScheduler] = {}

    def get(self, server: Server) -> ServerScheduler:
        sched = self._by_server.get(server.id)
        if sched is None:
            sched = ServerScheduler(
                server.id, server.owner_id, server.max_concurrent,
                single_model_mode=server.single_model_mode,
            )
            self._by_server[server.id] = sched
        else:
            sched.max_concurrent = max(1, server.max_concurrent)
            sched.owner_id = server.owner_id
            sched.single_model_mode = server.single_model_mode  # live re-read (#98)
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
    """A held slot that must be released exactly once (idempotent). Carries the model
    it was granted for so the scheduler can update its per-model accounting (#98)."""

    __slots__ = ("_model", "_released", "_sched")

    def __init__(self, sched: ServerScheduler, model: str = "") -> None:
        self._sched = sched
        self._model = model
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._sched.release(self._model)


async def acquire_slot(
    server: Server, user_id: int, rank: int, model: str = ""
) -> Slot:
    """Acquire a slot on `server`, queueing (priority-ordered) if it is saturated.

    `model` is the engine model id the request targets; on a `single_model_mode` server
    a different-model request queues until the model being served drains (#98).

    Raises OpenAI-format 503 (queue full) or 504 (queue timeout) per §6.2.
    """
    settings = get_settings()
    sched = scheduler_registry.get(server)
    if sched.try_acquire(model):
        return Slot(sched, model)

    # Busy → enqueue, subject to per-server and global caps.
    if sched.queue_full() or scheduler_registry.global_queued() >= settings.queue_global_depth:
        raise OpenAIAPIError(
            503, "Server queue is full; try again shortly",
            "rate_limit_error", code="queue_full", headers={"retry-after": "1"},
        )

    loop = asyncio.get_running_loop()
    entry = QueueEntry(
        rank=rank, enqueue_time=time.monotonic(), seq=next(_seq),
        future=loop.create_future(), user_id=user_id, model=model,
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
    return Slot(sched, model)
