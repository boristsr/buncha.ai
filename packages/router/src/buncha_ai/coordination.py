"""Cross-worker coordination: which processes are live, and which of them may do background work (#1176).

Every queue, slot counter, guard bucket and background loop in this router is per-process memory, and
#985's ruling was to refuse a second worker until that state has a shared home — Path A, shipped as
`worker_lease.py`. This module is the first piece of that home. Two primitives, both inert while the
guard holds and both load-bearing the moment it lifts:

* **The registry** (`workernode`) answers *how many workers are serving this database right now*.
  #985's singleton lease answers *may this process start*; a count is a different question, and every
  per-worker budget and queue backend has to ask it before it can divide anything. Rows expire on a
  heartbeat rather than on a shutdown write, because SIGKILL leaves no chance to delete a row and a
  stale count is worse than a missing one.
* **The leader lease** (`leaderlease`) answers *who runs this named loop*. Health probes, metrics
  snapshots, retention compaction, notification delivery, engine-key migration and pre-warm each repeat
  in every worker today (#985 §2): alerts arrive N times, engines are probed N times, the dashboard
  shows whichever worker snapshotted last, and `VACUUM` contends with itself. One row per loop name
  means exactly one worker does that work however many are live.

One worker claims every lease and renews every one, so a deployment that is not multi-worker runs the
same loops at the same cadence with the same first-pass timing: the lease costs one indexed write per
renew and changes no behaviour. That is deliberate — the groundwork has to be provable before the guard
that makes it necessary is lifted, and it must not alter the running fleet while it is being proved.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, delete, or_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select

from .db import get_session_factory
from .logging_config import get_logger
from .models import LeaderLease, WorkerNode, utcnow

log = get_logger("coordination")

# A live leader refreshes its lease every RENEW interval; a holder that stops refreshing is assumed
# gone after TTL, which is several renewals so one slow write cannot hand a healthy leader's loop to
# another process. Standby workers re-check on the same cadence, so a crash is picked up within one
# interval rather than waiting on a notification nothing can send.
LEADER_RENEW_S = 5.0
LEADER_TTL_S = 15.0
LEADER_STANDBY_S = 5.0

# A registry row is younger than this for as long as its process heartbeats (`worker_lease`'s own
# 2 s loop). The window is wider than the heartbeat so a stalled write does not drop a live worker
# out of the count, and narrower than a restart takes so a dead one stops being counted.
NODE_STALE_S = 30.0

# The background loops that act on the *fleet* rather than on one process's own work, so exactly one
# worker runs each of them (#985 §2: N alerts, N probes per machine, last-writer-wins snapshots,
# compaction contending with itself). The request-log writer is absent on purpose — it drains this
# process's own queue, so a lease would strand rows no other worker can flush. Named here because
# the boot claim, the shutdown release and the operator read all need the same list.
FLEET_LOOPS: tuple[str, ...] = (
    "health", "metrics", "retention", "notify", "engine-keys", "prewarm",
)


def _identity(pid: int | None, hostname: str | None) -> tuple[int, str]:
    return (os.getpid() if pid is None else pid,
            socket.gethostname() if hostname is None else hostname)


# --------------------------------------------------------------------------- worker registry
async def report_worker_node(
    worker_id: str, *, pid: int | None = None, hostname: str | None = None,
    now: datetime | None = None,
) -> None:
    """Create or refresh this worker's registry row. Called at boot and on every heartbeat."""
    pid, hostname = _identity(pid, hostname)
    now = now or utcnow()
    async with get_session_factory()() as session:
        stmt = sqlite_insert(WorkerNode).values(
            worker_id=worker_id, pid=pid, hostname=hostname, started_at=now, heartbeat_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[WorkerNode.worker_id],
            set_={"pid": pid, "hostname": hostname, "heartbeat_at": now},
        )
        await (await session.connection()).execute(stmt)
        await session.commit()


async def forget_worker_node(worker_id: str) -> None:
    """Drop this worker's registry row on a clean shutdown; a crash leaves a row that ages out."""
    async with get_session_factory()() as session:
        await (await session.connection()).execute(
            delete(WorkerNode).where(WorkerNode.worker_id == worker_id)
        )
        await session.commit()


async def live_workers(*, stale_s: float = NODE_STALE_S, now: datetime | None = None) -> list[WorkerNode]:
    """The worker processes still heartbeating — the count every shared budget divides by."""
    now = now or utcnow()
    cutoff = now - timedelta(seconds=stale_s)
    async with get_session_factory()() as session:
        return list(
            (await session.exec(
                select(WorkerNode).where(WorkerNode.heartbeat_at >= cutoff).order_by(WorkerNode.started_at)
            )).all()
        )


async def live_worker_count(*, stale_s: float = NODE_STALE_S, now: datetime | None = None) -> int:
    """How many workers are live. ``1`` is what selects the in-process fast path everywhere else."""
    return len(await live_workers(stale_s=stale_s, now=now))


# --------------------------------------------------------------------------- leader election
async def claim_leadership(
    name: str, holder: str, *, pid: int | None = None, hostname: str | None = None,
    ttl_s: float = LEADER_TTL_S, now: datetime | None = None,
) -> bool:
    """Take the lease for loop ``name``, or report that a live holder still owns it.

    One statement, so two processes starting at once cannot both win: the insert takes an absent row,
    and the conflict update only fires for the current holder or for a lease whose heartbeat has gone
    stale. A loser reads 0 affected rows rather than reading and then racing on what it read.
    """
    pid, hostname = _identity(pid, hostname)
    now = now or utcnow()
    cutoff = now - timedelta(seconds=ttl_s)
    async with get_session_factory()() as session:
        stmt = sqlite_insert(LeaderLease).values(
            name=name, holder=holder, pid=pid, hostname=hostname, acquired_at=now, heartbeat_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[LeaderLease.name],
            set_={
                "holder": holder, "pid": pid, "hostname": hostname, "heartbeat_at": now,
                # A renew by the current holder keeps the moment it took the loop; only a takeover
                # from a stale holder re-stamps `acquired_at`. Renewing the same worker is not a new
                # acquisition, and an operator reading this route to ask "how long has this worker
                # been running the health probes" would get a number that resets every 5 s.
                "acquired_at": case(
                    (LeaderLease.holder == holder, LeaderLease.acquired_at), else_=now,
                ),
            },
            where=or_(LeaderLease.holder == holder, LeaderLease.heartbeat_at < cutoff),
        )
        result = await (await session.connection()).execute(stmt)
        await session.commit()
        return int(result.rowcount or 0) == 1


async def renew_leadership(
    name: str, holder: str, *, now: datetime | None = None,
) -> bool:
    """Refresh the lease while ``holder`` still owns it; ``False`` means somebody else took over."""
    now = now or utcnow()
    async with get_session_factory()() as session:
        result = await (await session.connection()).execute(
            LeaderLease.__table__.update()
            .where(LeaderLease.name == name, LeaderLease.holder == holder)
            .values(heartbeat_at=now)
        )
        await session.commit()
        return int(result.rowcount or 0) == 1


async def release_leadership(name: str, holder: str) -> bool:
    """Give the lease back on a clean shutdown so the next start does not wait for the TTL."""
    async with get_session_factory()() as session:
        result = await (await session.connection()).execute(
            delete(LeaderLease).where(LeaderLease.name == name, LeaderLease.holder == holder)
        )
        await session.commit()
        return int(result.rowcount or 0) == 1


async def leader_snapshot(
    *, stale_s: float = LEADER_TTL_S, now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Every named loop, who holds it, and whether that holder is still refreshing it."""
    now = now or utcnow()
    cutoff = now - timedelta(seconds=stale_s)
    async with get_session_factory()() as session:
        rows = (await session.exec(select(LeaderLease).order_by(LeaderLease.name))).all()
    return [
        {
            "name": row.name,
            "holder": row.holder,
            "pid": row.pid,
            "hostname": row.hostname,
            "acquired_at": row.acquired_at,
            "heartbeat_at": row.heartbeat_at,
            "leading": row.heartbeat_at >= cutoff,
        }
        for row in rows
    ]


async def run_as_leader(
    name: str, holder: str, factory: Callable[[], Coroutine[None, None, None]],
    *, renew_s: float = LEADER_RENEW_S, ttl_s: float = LEADER_TTL_S,
    standby_s: float = LEADER_STANDBY_S,
) -> None:
    """Run ``factory()`` only while this worker holds the lease for ``name``.

    ``factory`` is the loop itself (`health_check_loop`, `retention_loop`, …) — it sleeps on its own
    cadence, so the renewal runs beside it rather than inside it. Losing the lease cancels the loop
    and drops back to standby, where the next claim attempt happens on the standby cadence: a leader
    that dies hands the work over within one TTL, and a worker that comes back takes it only when the
    lease is actually free.

    A renewal that cannot be written is a lease that is lost (#1227's ruling B), not a reason to end
    this task: a `VACUUM` holding the database's exclusive lock used to raise through here and end the
    loop for the process's lifetime while the lease stayed claimed, because the release was reached
    only on the returned path. Now the failure is reported (`leader_renewal_failed`, never swallowed,
    #1176), the loop stops, the lease is released, and the standby cadence below re-claims — the work
    resumes as soon as the database answers, and in a multi-worker fleet the released lease goes to
    whoever can run it instead of aging out over a TTL. A claim that cannot reach the database — the
    same lock hits a standby worker's next claim and this re-claim — is reported
    (`leader_claim_failed`) and retried on the standby cadence rather than ending the task.

    Cancelling this task cancels the loop it is running, so the shutdown path in `main.py` is
    unchanged: one `cancel()` per background task.
    """
    while True:
        try:
            claimed = await claim_leadership(name, holder, ttl_s=ttl_s)
        except Exception as exc:
            # #1227: a claim that cannot reach the database is not "someone else leads". Report it
            # and stay on the standby cadence; letting it out of here would end the loop for the
            # process's lifetime on one lock collision.
            log.warning("leader_claim_failed", loop=name, worker_id=holder, error=str(exc))
            await asyncio.sleep(standby_s)
            continue
        if not claimed:
            await asyncio.sleep(standby_s)
            continue
        task: asyncio.Task[None] = asyncio.create_task(factory(), name=f"{name}-leader")
        returned = False
        renewal_failed = False
        try:
            while True:
                await asyncio.sleep(renew_s)
                if task.done():
                    # A loop that died loudly is not a loop to restart: `result()` raises its
                    # exception here, where the task awaiting this one can see it, instead of the
                    # failure vanishing with the inner task.
                    task.result()
                    returned = True
                    break
                try:
                    renewed = await renew_leadership(name, holder)
                except Exception as exc:
                    # #1227 ruling B: a renewal that cannot be written — `database is locked` after
                    # `busy_timeout` expires during a `VACUUM`, among others — is a lease that is
                    # lost. Report it, then take the loss path below: stop the loop, release, fall
                    # back to the standby cadence.
                    log.warning("leader_renewal_failed", loop=name, worker_id=holder,
                                error=str(exc))
                    renewal_failed = True
                    break
                if not renewed:
                    log.warning("leadership_lost", loop=name, worker_id=holder)
                    break
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if returned:
            # A loop that finished on its own keeps no lease: handing it back means the next start,
            # or another worker, does not wait out the TTL for a loop nobody is running.
            await release_leadership(name, holder)
            return
        if renewal_failed:
            # #1227's stuck-lease half: the exception path must reach the release, not only the
            # returned path — otherwise this worker holds a lease nobody is running until the TTL
            # expires. Best effort: if the database is still locked the release fails too, the lease
            # ages out over the TTL as before, and the claim above keeps retrying on the standby
            # cadence. Either way the failure is on the record.
            try:
                await release_leadership(name, holder)
            except Exception as exc:
                log.warning("leader_lease_release_failed", loop=name, worker_id=holder,
                            error=str(exc))
