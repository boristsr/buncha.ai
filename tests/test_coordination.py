"""#1176 stage 1: who is live, and which of them may run each fleet loop.

Two primitives, both inert while #985's boot guard refuses a second process and both load-bearing the
moment it lifts:

* the **worker registry** (`workernode`) — one heartbeated row per live process, so "how many workers
  are serving" is a question a shared budget can answer instead of assuming one;
* the **leader lease** (`leaderlease`) — one row per fleet loop naming the worker entitled to run it,
  which is what stops #985 §2's duplication: N alerts, N probes per machine, last-writer-wins
  snapshots, and compaction contending with itself.

The lease is tested against a second holder rather than only against itself: a claim that always
succeeds would pass every single-worker test and still hand the same loop to two processes.
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai import coordination
from buncha_ai.coordination import (
    NODE_STALE_S,
    claim_leadership,
    forget_worker_node,
    leader_snapshot,
    live_worker_count,
    live_workers,
    release_leadership,
    renew_leadership,
    report_worker_node,
    run_as_leader,
)
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import AdminApiToken, LeaderLease, User, WorkerNode, utcnow
from buncha_ai.monitor.retention import prune_expired
from buncha_ai.worker_lease import MULTI_WORKER_SUPPORTED


def _clear() -> None:
    async def _go() -> None:
        async with get_session_factory()() as session:
            await session.exec(WorkerNode.__table__.delete())
            await session.exec(LeaderLease.__table__.delete())
            await session.commit()
    asyncio.run(_go())


# --------------------------------------------------------------------------- the registry
def test_the_registry_counts_processes_and_stops_counting_silent_ones():
    _clear()
    asyncio.run(report_worker_node("w1", pid=41001, hostname="box-a"))
    asyncio.run(report_worker_node("w2", pid=41002, hostname="box-b"))
    assert asyncio.run(live_worker_count()) == 2

    # A process that stopped heartbeating is not a worker: it must leave the count on its own, because
    # SIGKILL gives it no chance to delete its row.
    asyncio.run(report_worker_node("w3", pid=41003, hostname="box-c",
                                   now=utcnow() - timedelta(seconds=NODE_STALE_S + 5)))
    assert asyncio.run(live_worker_count()) == 2
    assert len(asyncio.run(live_workers())) == 2
    # Retention deletes the ghost rather than leaving it to age forever: the row is the count, and a
    # stale row is a phantom worker every shared budget would divide by.
    assert asyncio.run(prune_expired())["worker_node"] == 1

    # A clean shutdown removes the row immediately.
    asyncio.run(forget_worker_node("w1"))
    assert asyncio.run(live_worker_count()) == 1
    _clear()


def test_a_heartbeat_refreshes_a_row_without_rewriting_when_it_started():
    _clear()
    start = utcnow()
    asyncio.run(report_worker_node("w1", pid=41101, hostname="box-a", now=start))
    asyncio.run(report_worker_node("w1", pid=41101, hostname="box-a",
                                   now=start + timedelta(seconds=10)))

    async def _read() -> WorkerNode:
        async with get_session_factory()() as session:
            return (await session.exec(select(WorkerNode))).one()

    row = asyncio.run(_read())
    assert row.started_at == start, "a heartbeat must not reset the boot time"
    assert row.heartbeat_at >= start + timedelta(seconds=10)
    _clear()


def test_startup_registers_the_worker_and_a_clean_shutdown_removes_it():
    _clear()
    with TestClient(app):
        assert asyncio.run(live_worker_count()) == 1, "boot must register this process"
    assert asyncio.run(live_worker_count()) == 0, (
        "a clean shutdown must not leave a row that reads as a live worker"
    )
    _clear()


# --------------------------------------------------------------------------- the leader lease
def test_a_live_lease_is_held_by_one_worker_and_refused_to_another():
    _clear()
    assert asyncio.run(claim_leadership("health", "w1")) is True
    assert asyncio.run(claim_leadership("health", "w2")) is False, (
        "two workers must not both run the health probes"
    )
    assert asyncio.run(renew_leadership("health", "w1")) is True
    assert asyncio.run(renew_leadership("health", "w2")) is False, (
        "a non-holder must not refresh a lease it does not own"
    )
    assert asyncio.run(release_leadership("health", "w2")) is False
    assert asyncio.run(release_leadership("health", "w1")) is True
    assert asyncio.run(claim_leadership("health", "w2")) is True
    asyncio.run(release_leadership("health", "w2"))
    _clear()


def test_a_dead_leader_loses_the_lease_and_another_worker_takes_the_loop():
    _clear()
    started = utcnow()
    assert asyncio.run(claim_leadership("prewarm", "w1", ttl_s=15.0, now=started)) is True
    # w1 stops refreshing (crashed). Inside the TTL nobody may take it; past the TTL the loop moves.
    assert asyncio.run(claim_leadership("prewarm", "w2", ttl_s=15.0,
                                        now=started + timedelta(seconds=10))) is False
    assert asyncio.run(claim_leadership("prewarm", "w2", ttl_s=15.0,
                                        now=started + timedelta(seconds=20))) is True
    assert asyncio.run(renew_leadership("prewarm", "w1", now=started + timedelta(seconds=21))) is False
    asyncio.run(release_leadership("prewarm", "w2"))
    _clear()


def test_a_renew_by_the_holder_does_not_reset_when_it_took_the_loop():
    """`acquired_at` answers "how long has this worker run this loop", so a refresh must not move it."""
    _clear()
    started = utcnow()
    asyncio.run(claim_leadership("health", "w1", now=started))
    asyncio.run(claim_leadership("health", "w1", now=started + timedelta(seconds=5)))
    assert asyncio.run(renew_leadership("health", "w1", now=started + timedelta(seconds=10))) is True

    async def _acquired() -> datetime:
        async with get_session_factory()() as session:
            row = (await session.exec(
                select(LeaderLease).where(LeaderLease.name == "health")
            )).one()
            return datetime.fromisoformat(row.acquired_at.isoformat())

    assert asyncio.run(_acquired()) == started, "a renew is not a new acquisition"
    # A takeover from a stale holder *is* a new acquisition, and must be stamped as one.
    assert asyncio.run(claim_leadership("health", "w2", ttl_s=15.0,
                                        now=started + timedelta(seconds=40))) is True
    assert asyncio.run(_acquired()) == started + timedelta(seconds=40)
    asyncio.run(release_leadership("health", "w2"))
    _clear()


def test_the_snapshot_reports_each_loop_and_whether_its_holder_is_still_leading():
    _clear()
    started = utcnow()
    asyncio.run(claim_leadership("notify", "w1", ttl_s=15.0, now=started))
    rows = asyncio.run(leader_snapshot(now=started + timedelta(seconds=5)))
    assert [r["name"] for r in rows] == ["notify"]
    assert rows[0]["holder"] == "w1" and rows[0]["leading"] is True
    rows = asyncio.run(leader_snapshot(now=started + timedelta(seconds=40)))
    assert rows[0]["leading"] is False, "a stale heartbeat is reported as up for grabs"
    asyncio.run(release_leadership("notify", "w1"))
    _clear()


# --------------------------------------------------------------------------- run_as_leader
def test_only_the_leader_runs_the_loop_and_a_standby_worker_does_not():
    _clear()
    ran_a = asyncio.Event()
    ran_b = asyncio.Event()

    async def scenario() -> None:
        park = asyncio.Event()  # a loop body that only ever stops by cancellation

        async def loop_a() -> None:
            ran_a.set()
            await park.wait()

        async def loop_b() -> None:
            ran_b.set()
            await park.wait()

        await claim_leadership("health", "w1", ttl_s=0.3)
        task_a = asyncio.create_task(
            run_as_leader("health", "w1", loop_a, renew_s=0.05, ttl_s=0.3, standby_s=0.05))
        await asyncio.wait_for(ran_a.wait(), 1.0)
        task_b = asyncio.create_task(
            run_as_leader("health", "w2", loop_b, renew_s=0.05, ttl_s=0.3, standby_s=0.05))
        await asyncio.sleep(0.25)
        assert not ran_b.is_set(), "the standby worker ran a loop it does not hold the lease for"
        task_a.cancel()
        task_b.cancel()
        for task in (task_a, task_b):
            with contextlib.suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    _clear()


def test_the_loop_hands_over_when_a_leader_stops_refreshing():
    _clear()
    ran_b = asyncio.Event()

    async def scenario() -> None:
        park = asyncio.Event()

        async def loop_b() -> None:
            ran_b.set()
            await park.wait()

        # w1 holds the lease and then stops refreshing it — the crashed-leader shape the TTL exists
        # for. Nothing runs in w1: the point is that the lease alone must not keep the loop parked.
        await claim_leadership("retention", "w1", ttl_s=0.2)
        # w1's lease is held but nobody refreshes it — the crashed-leader shape the TTL exists for.
        task_b = asyncio.create_task(
            run_as_leader("retention", "w2", loop_b, renew_s=0.05, ttl_s=0.2, standby_s=0.05))
        await asyncio.wait_for(ran_b.wait(), 1.5)
        task_b.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task_b

    asyncio.run(scenario())
    _clear()


def test_cancelling_the_leader_task_stops_the_loop_it_was_running():
    """`main.py` cancels one task per background loop; the loop inside must stop with it."""
    _clear()
    stopped = asyncio.Event()
    started = asyncio.Event()

    async def scenario() -> None:
        park = asyncio.Event()

        async def loop() -> None:
            started.set()
            try:
                await park.wait()
            except asyncio.CancelledError:
                stopped.set()
                raise

        task = asyncio.create_task(run_as_leader("metrics", "w1", loop,
                                                 renew_s=0.05, ttl_s=1.0, standby_s=0.05))
        await asyncio.wait_for(started.wait(), 1.0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert stopped.is_set(), "the inner loop outlived its leader task"

    asyncio.run(scenario())
    _clear()


def test_a_loop_that_finishes_gives_its_lease_back_and_is_not_restarted():
    """A loop that returns stays stopped, and the lease must not sit held for the next start."""
    _clear()

    async def scenario() -> None:
        async def loop() -> None:
            return  # the shape a loop that ends on its own has

        task = asyncio.create_task(run_as_leader("metrics", "w1", loop,
                                                 renew_s=0.05, ttl_s=5.0, standby_s=0.05))
        await asyncio.wait_for(task, 1.5)
        assert await claim_leadership("metrics", "w2", ttl_s=5.0) is True, (
            "a finished loop left its lease held, so nothing could take it up"
        )
        await release_leadership("metrics", "w2")

    asyncio.run(scenario())
    _clear()


def test_a_failed_renewal_releases_the_lease_and_the_loop_resumes(monkeypatch):
    """#1227 ruling B: a renewal that cannot be written is a lease that is lost.

    The measured shape: a `VACUUM` holds the database's exclusive lock, a renewal lands inside that
    window and raises after `busy_timeout`. Before the ruling that ended `run_as_leader` for the
    process's lifetime while the lease stayed claimed — the release was reached only on the returned
    path. Now the failure is reported, the loop stops, the lease is released, and the standby cadence
    re-claims: the work resumes as soon as the database answers, and the re-claim re-stamps
    `acquired_at`, which is how this test sees the release happen.
    """
    _clear()
    ran = asyncio.Event()
    stopped = asyncio.Event()
    second = asyncio.Event()
    park = asyncio.Event()

    async def scenario() -> None:
        real_renew = coordination.renew_leadership
        failed_once = False

        async def flaky_renew(name: str, holder: str, *, now=None):
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise sqlite3.OperationalError("database is locked")
            return await real_renew(name, holder, now=now)

        async def loop() -> None:
            (ran if not ran.is_set() else second).set()
            try:
                await park.wait()
            except asyncio.CancelledError:
                stopped.set()
                raise

        monkeypatch.setattr(coordination, "renew_leadership", flaky_renew)
        task = asyncio.create_task(run_as_leader("health", "w1", loop,
                                                 renew_s=0.05, ttl_s=1.0, standby_s=0.05))
        await asyncio.wait_for(ran.wait(), 1.5)
        before = (await leader_snapshot())[0]["acquired_at"]
        await asyncio.wait_for(stopped.wait(), 1.5)  # the failed renewal stopped the loop…
        await asyncio.wait_for(second.wait(), 1.5)   # …and the standby cadence resumed the work
        after = (await leader_snapshot())[0]["acquired_at"]
        assert after > before, (
            "the lease was never released: the exception path must reach the release, not only "
            "the returned path (#1227)")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with capture_logs() as logs:
        asyncio.run(scenario())
    _clear()
    failures = [e for e in logs if e.get("event") == "leader_renewal_failed"]
    assert failures, "the failed renewal was swallowed; #1176 requires it reported"
    assert "database is locked" in failures[0]["error"]


def test_a_claim_that_cannot_reach_the_database_stays_on_standby(monkeypatch):
    """#1227: the same lock hits the claim itself, and a claim must not end the task.

    A standby worker's next claim — and the re-claim after a failed renewal — land on the same
    `VACUUM` lock. Letting that raise would end the loop for the process's lifetime, which is the
    bug the ruling removes on the renewal side; on the claim side the answer is the standby cadence:
    report it (`leader_claim_failed`) and try again when the database answers.
    """
    _clear()
    ran = asyncio.Event()
    park = asyncio.Event()

    async def scenario() -> None:
        real_claim = coordination.claim_leadership
        failed_once = False

        async def flaky_claim(name: str, holder: str, **kwargs):
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise sqlite3.OperationalError("database is locked")
            return await real_claim(name, holder, **kwargs)

        async def loop() -> None:
            ran.set()
            await park.wait()

        monkeypatch.setattr(coordination, "claim_leadership", flaky_claim)
        task = asyncio.create_task(run_as_leader("metrics", "w1", loop,
                                                 renew_s=0.05, ttl_s=1.0, standby_s=0.05))
        await asyncio.wait_for(ran.wait(), 1.5)  # the failed claim did not end the task
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with capture_logs() as logs:
        asyncio.run(scenario())
    _clear()
    failures = [e for e in logs if e.get("event") == "leader_claim_failed"]
    assert failures, "the failed claim was swallowed; #1176 requires it reported"
    assert "database is locked" in failures[0]["error"]


# --------------------------------------------------------------------------- the operator read
def _admin_token() -> str:
    """Mint a throwaway admin token for this module's own account."""
    from buncha_ai.auth.tokens import generate_admin_token, hash_token

    plaintext: str = generate_admin_token()

    async def _store() -> None:
        async with get_session_factory()() as session:
            admin = (await session.exec(
                select(User).where(User.username == "admin", User.deleted_at.is_(None))
            )).one()
            session.add(AdminApiToken(
                user_id=admin.id, token_hash=hash_token(plaintext), name="coordination-test",
                created_at=utcnow(),
            ))
            await session.commit()

    asyncio.run(_store())
    return plaintext


def test_the_workers_route_names_the_live_worker_and_its_leases():
    _clear()
    with TestClient(app) as client:
        token = _admin_token()
        r = client.get("/admin/api/v1/workers", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["live_workers"] == 1
        assert body["workers"][0]["worker_id"]
        assert {row["name"] for row in body["leaders"]} >= {"health", "metrics", "retention",
                                                            "notify", "engine-keys", "prewarm"}
        assert all(row["leading"] for row in body["leaders"])
        # The refusal is the honest part of this read: a second worker is still refused at boot.
        assert body["multi_worker_supported"] is MULTI_WORKER_SUPPORTED is False


def test_the_workers_route_is_admin_only():
    _clear()
    with TestClient(app) as client:
        assert client.get("/admin/api/v1/workers").status_code == 401
