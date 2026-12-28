"""Single-worker lease checked at boot (#985).

Every queue slot, connection pin, warmth entry, rate-guard bucket and background loop in this
router is held in process memory, and the SQLite file has one writer slot. Running two worker
processes against one database (``uvicorn --workers N``, gunicorn pre-fork, or a second replica on
the same volume) therefore does not scale safely: guards multiply, alerts and probes duplicate,
retention compaction contends, and a fleet-queue award cannot wake a waiter parked in another
process. Path A of #985's ruling is to refuse that deployment rather than serve silently wrong
answers.

One singleton ``workerlease`` row carries the active process's id, pid, host and heartbeat. Startup
claims the lease before any background loop starts; a fresh heartbeat on someone else's row refuses
boot with an operator-facing message, while a stale row (a crashed process) can be taken over. A
clean shutdown releases the row so the next start needs no wait.

Claiming the lease also stamps this process into the ``workernode`` registry and releases removes it
(#1176): the lease is the mutex, the registry is the count, and the shared queue backend and every
per-worker budget need the count before they can divide anything.
"""
from __future__ import annotations

import asyncio
import os
import socket
import threading
import uuid
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, update
from sqlalchemy.exc import IntegrityError

from .coordination import forget_worker_node, report_worker_node
from .db import get_session_factory
from .logging_config import get_logger
from .models import WorkerLease, utcnow

WORKER_LEASE_ID = 1
# A live worker refreshes this often; a crashed one is considered gone after STALE_AFTER_S.
# The gap is deliberately several heartbeats so a slow SQLite write cannot make a healthy
# single worker look dead to a concurrent restart.
HEARTBEAT_INTERVAL_S = 2.0
STALE_AFTER_S = 30.0

# Whether a second process against this database is allowed today (#985 Path A, #1176).
#
# `False` while any state listed in `docs/deployment.md` § Multi-worker deployments is still
# per-process: the queue's parked waiters, slot arithmetic, warmth and residency, conversation
# identity, connection pins, route-gap memory and a tunnel agent's socket. #1176 builds the
# coordination substrate beneath them — the registry and the leader leases first — and this flag
# flips with the stage that gives the last of that state a shared home. It is one constant rather
# than prose in two places so the admin read (`GET /admin/api/v1/workers`) and any future guard
# cannot disagree about what a second worker means right now.
MULTI_WORKER_SUPPORTED = False

log = get_logger("worker_lease")

# A second lifespan in the *same* process is not a second worker (the real guard is one process per
# database): test harnesses intentionally nest TestClient(app) contexts, and some embedders run
# more than one app object in one process. Track local ownership so a nested start shares the
# holder's lease and only the last release deletes the row. A second OS process has a different pid
# and never matches this map, so it still refuses at boot.
_local_lock = threading.Lock()
_local_leases: dict[tuple[int, str], tuple[str, int]] = {}


def _local_acquire(pid: int, hostname: str) -> str | None:
    with _local_lock:
        entry = _local_leases.get((pid, hostname))
        if entry is None:
            return None
        worker_id, count = entry
        _local_leases[(pid, hostname)] = (worker_id, count + 1)
        return worker_id


def _local_register(pid: int, hostname: str, worker_id: str) -> None:
    with _local_lock:
        _local_leases[(pid, hostname)] = (worker_id, 1)


def reset_local_leases() -> None:
    """Drop this process's local lease bookkeeping; the schema reset removed the database row (#148)."""
    with _local_lock:
        _local_leases.clear()


def _local_release(worker_id: str) -> tuple[tuple[int, str] | None, bool, int]:
    """(key, owned here?, remaining local starts) — only when 0 may the database row be deleted."""
    with _local_lock:
        for key, (owned, count) in list(_local_leases.items()):
            if owned != worker_id:
                continue
            if count > 1:
                _local_leases[key] = (owned, count - 1)
                return key, True, count - 1
            del _local_leases[key]
            return key, True, 0
    return None, False, 0


class WorkerAlreadyRunningError(RuntimeError):
    """A live worker already holds this database's singleton lease; this process must not start."""


def _describe_holder(holder: WorkerLease) -> str:
    return (
        f"pid {holder.pid} on {holder.hostname or 'unknown host'} "
        f"(worker {holder.worker_id}, heartbeat {holder.heartbeat_at.isoformat()})"
    )


async def claim_worker_lease(
    *, worker_id: str | None = None, stale_after_s: float = STALE_AFTER_S,
    now: datetime | None = None, pid: int | None = None, hostname: str | None = None,
) -> str:
    """Claim the singleton worker lease or raise :class:`WorkerAlreadyRunningError`.

    The row is inserted when absent; a concurrent pair of starts is settled by the primary key
    (one insert wins, the other sees the row and refuses) and a stale takeover is settled by a
    conditional UPDATE, so two processes starting after a crash cannot both take the lease.
    """
    now = now or utcnow()
    pid = os.getpid() if pid is None else pid
    hostname = socket.gethostname() if hostname is None else hostname
    existing_local = _local_acquire(pid, hostname)
    if existing_local is not None:
        return existing_local
    worker_id = worker_id or uuid.uuid4().hex
    cutoff = now - timedelta(seconds=stale_after_s)
    async with get_session_factory()() as session:
        if await session.get(WorkerLease, WORKER_LEASE_ID) is None:
            session.add(WorkerLease(
                id=WORKER_LEASE_ID, worker_id=worker_id, pid=pid, hostname=hostname,
                started_at=now, heartbeat_at=now,
            ))
            try:
                await session.commit()
                _local_register(pid, hostname, worker_id)
                await report_worker_node(worker_id, pid=pid, hostname=hostname, now=now)
                return worker_id
            except IntegrityError:
                await session.rollback()
        result = await session.exec(
            update(WorkerLease)
            .where(
                WorkerLease.id == WORKER_LEASE_ID,
                or_(WorkerLease.worker_id == worker_id, WorkerLease.heartbeat_at < cutoff),
            )
            .values(
                worker_id=worker_id, pid=pid, hostname=hostname,
                started_at=now, heartbeat_at=now,
            )
        )
        await session.commit()
        if result.rowcount == 1:
            _local_register(pid, hostname, worker_id)
            await report_worker_node(worker_id, pid=pid, hostname=hostname, now=now)
            return worker_id
        holder = await session.get(WorkerLease, WORKER_LEASE_ID)
        if holder is None:
            # The row vanished between the check and the claim; one retry lets a clean race
            # (a shutdown release landing mid-boot) succeed rather than fail with nothing to name.
            return await claim_worker_lease(
                worker_id=worker_id, stale_after_s=stale_after_s, now=now, pid=pid,
                hostname=hostname,
            )
        # #1176 item 7: this sentence is the only place a second process learns *why* it is refused, and
        # the reason is a moving list. Stage 1's leases and stage 2's settings stamp have already made
        # part of the old list true, so a refusal that only says "one worker" now under-states what a
        # worker shares — and an operator who reads the shared half as a licence to lift
        # `uvicorn --workers` gets N queues, N slot counters and N times `max_concurrent` on one engine.
        # Both halves are therefore stated here, with the full inventory in the document it points at.
        raise WorkerAlreadyRunningError(
            "This router supports one worker process per database: another worker is already "
            f"running ({_describe_holder(holder)}). Stop the other process — do not launch with "
            "uvicorn --workers / gunicorn pre-fork or run a second replica against the same "
            f"database. If that process crashed, its lease expires after {stale_after_s:g} s and "
            "this worker can start then. "
            "What #1176 shares across workers today: the worker registry, one leader lease per fleet "
            "loop (health, metrics, retention, notify, engine-keys, prewarm run in exactly one "
            "worker), the settings document (a Save reaches every worker within 2 s), and #839's stamp "
            "on admission's cached read-set. "
            "What it does not share, and why this refusal stays: the fleet-wide queue and the slot "
            "counters, so N workers would admit N × max_concurrent on one engine; the single-model "
            "gate; warmth and residency; conversation and route-gap memory; connection pins' write "
            "buffers; the per-process guard and limiter windows; and a tunnel agent's connection. "
            "Full inventory: docs/deployment.md § Multi-worker deployments are refused at startup."
        )


async def heartbeat_worker_lease(worker_id: str, *, now: datetime | None = None) -> bool:
    """Refresh the heartbeat only if ``worker_id`` still owns the row; False if it was lost."""
    now = now or utcnow()
    async with get_session_factory()() as session:
        result = await session.exec(
            update(WorkerLease)
            .where(WorkerLease.id == WORKER_LEASE_ID, WorkerLease.worker_id == worker_id)
            .values(heartbeat_at=now)
        )
        await session.commit()
        return result.rowcount == 1


async def release_worker_lease(worker_id: str) -> bool:
    """Remove the lease row if ``worker_id`` owns it (clean shutdown).

    Nested lifespans in one process share a holder; the row is removed only when the last local
    holder releases. A standalone claim/release of the same process behaves as before.
    """
    key, owned_locally, remaining = _local_release(worker_id)
    if owned_locally and remaining > 0:
        return True
    try:
        async with get_session_factory()() as session:
            result = await session.exec(
                delete(WorkerLease).where(
                    WorkerLease.id == WORKER_LEASE_ID, WorkerLease.worker_id == worker_id,
                )
            )
            await session.commit()
        # The registry row belongs to this process whether or not it still owned the lease (#1176):
        # a worker that lost a stale takeover is still leaving, and a row left behind would be counted
        # as a live worker by everything that divides a budget by the worker count.
        await forget_worker_node(worker_id)
        return result.rowcount == 1
    except Exception as exc:
        # A shutdown with the database pool exhausted must not fail the teardown, and the local
        # lease is kept so the same process (a test harness or embedded app) can still acquire it
        # and try the delete again when the pool is back. #985/#395
        if owned_locally and key is not None:
            with _local_lock:
                _local_leases[key] = (worker_id, 1)
        log.warning("worker_lease_release_failed", worker_id=worker_id,
                    error=type(exc).__name__)
        return False


async def worker_heartbeat_loop(worker_id: str, interval_s: float = HEARTBEAT_INTERVAL_S) -> None:
    """Keep the lease fresh while this process is alive; stop if another worker took it over.

    The same tick refreshes this worker's registry row (#1176): the lease says *may I start*, the
    registry says *am I still here*, and the count the shared budgets divide by is only trustworthy if
    both are stamped by the one clock this process already keeps running.
    """
    while True:
        await asyncio.sleep(interval_s)
        try:
            await report_worker_node(worker_id)
            if not await heartbeat_worker_lease(worker_id):
                log.warning(
                    "worker_lease_lost", worker_id=worker_id,
                    note="another worker took over the lease; this process is no longer the owner",
                )
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a transient DB fault must not kill the loop silently
            log.warning(
                "worker_lease_heartbeat_failed", worker_id=worker_id, error=type(exc).__name__,
            )
