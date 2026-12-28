"""#985 Path A: a second worker process against one database is refused at startup.

The guard is a singleton `workerlease` row with a heartbeat. One live worker owns it; a second
process (a different pid) is refused with the holder named; a crashed worker's stale lease can be
taken over; a clean shutdown removes the row. Nested lifespans in the same process share the lease
because they are not a second worker process.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import WorkerLease, utcnow
from buncha_ai.worker_lease import (
    WorkerAlreadyRunningError,
    claim_worker_lease,
    heartbeat_worker_lease,
    release_worker_lease,
)


def _clear_lease() -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            row = await s.get(WorkerLease, 1)
            if row is not None:
                await s.delete(row)
                await s.commit()
    asyncio.run(_go())


def _lease() -> WorkerLease | None:
    async def _go() -> WorkerLease | None:
        async with get_session_factory()() as s:
            return await s.get(WorkerLease, 1)
    return asyncio.run(_go())


def test_second_process_is_refused_and_release_frees_the_lease():
    _clear_lease()
    w1 = asyncio.run(claim_worker_lease(worker_id="w1", pid=41001, hostname="host-a"))
    assert w1 == "w1"
    row = _lease()
    assert row is not None and row.worker_id == "w1" and row.pid == 41001
    with pytest.raises(WorkerAlreadyRunningError) as got:
        asyncio.run(claim_worker_lease(worker_id="w2", pid=41002, hostname="host-b"))
    assert "41001" in str(got.value) and "host-a" in str(got.value) and "w1" in str(got.value)
    assert asyncio.run(release_worker_lease("w1")) is True
    assert _lease() is None
    assert asyncio.run(claim_worker_lease(worker_id="w2", pid=41002, hostname="host-b")) == "w2"
    asyncio.run(release_worker_lease("w2"))
    _clear_lease()


def test_the_refusal_names_what_is_shared_and_what_is_not():
    """#1176 item 7: the guard's reason moves, so the sentence has to carry both halves of it.

    #1176's first two stages already share state the original refusal implied was impossible — the
    registry, the six fleet-loop leases, the settings stamp, #839's admission-cache stamp — while the
    queue, the slot counters and the residency memory remain per-process. A refusal that names only the
    first half invites an operator to lift `uvicorn --workers` into N × `max_concurrent` on one engine;
    one that names only the second keeps them waiting on work that has landed. The message therefore
    states both lists and points at the inventory, and this test is what stops it drifting.
    """
    _clear_lease()
    asyncio.run(claim_worker_lease(worker_id="w1", pid=44001, hostname="host-d"))
    with pytest.raises(WorkerAlreadyRunningError) as got:
        asyncio.run(claim_worker_lease(worker_id="w2", pid=44002, hostname="host-e"))
    message = str(got.value)
    for phrase in ("worker registry", "leader lease", "settings", "#839"):
        assert phrase in message, f"the refusal must name the state it shares, missing {phrase!r}"
    for phrase in ("queue", "slot", "max_concurrent", "single-model", "residency", "tunnel"):
        assert phrase in message, f"the refusal must name what still binds it, missing {phrase!r}"
    assert "docs/deployment.md" in message, "and say where the full inventory is"
    assert asyncio.run(release_worker_lease("w1")) is True
    _clear_lease()


def test_a_stale_lease_from_a_crashed_worker_can_be_taken_over():
    _clear_lease()
    old = utcnow() - timedelta(seconds=120)

    async def _seed_stale() -> None:
        async with get_session_factory()() as s:
            s.add(WorkerLease(id=1, worker_id="crashed", pid=42001, hostname="dead-host",
                              started_at=old, heartbeat_at=old))
            await s.commit()

    asyncio.run(_seed_stale())
    w = asyncio.run(claim_worker_lease(worker_id="fresh", pid=42002, hostname="live-host",
                                       stale_after_s=30.0))
    assert w == "fresh"
    row = _lease()
    assert row is not None and row.worker_id == "fresh" and row.pid == 42002
    asyncio.run(release_worker_lease("fresh"))
    _clear_lease()


def test_heartbeat_only_refreshes_its_own_lease():
    _clear_lease()
    asyncio.run(claim_worker_lease(worker_id="hb", pid=43001, hostname="host-c"))
    row = _lease()
    assert row is not None
    before = row.heartbeat_at
    later = before + timedelta(seconds=5)
    assert asyncio.run(heartbeat_worker_lease("hb", now=later)) is True
    row = _lease()
    assert row is not None and row.heartbeat_at >= later
    assert asyncio.run(heartbeat_worker_lease("someone-else")) is False
    assert asyncio.run(release_worker_lease("someone-else")) is False
    assert asyncio.run(release_worker_lease("hb")) is True
    _clear_lease()


def test_startup_claims_and_shutdown_releases_the_lease():
    _clear_lease()
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200
        row = _lease()
        assert row is not None, "boot must claim the worker lease"
        assert row.worker_id
    assert _lease() is None, "a clean shutdown releases the lease for the next start"


def test_boot_refuses_when_a_live_worker_holds_the_lease():
    _clear_lease()

    async def _seed_live() -> None:
        now = utcnow()
        async with get_session_factory()() as s:
            s.add(WorkerLease(id=1, worker_id="live", pid=44001, hostname="other-box",
                              started_at=now, heartbeat_at=now))
            await s.commit()

    asyncio.run(_seed_live())
    try:
        with pytest.raises(WorkerAlreadyRunningError) as got:
            with TestClient(app):
                pass
        assert "44001" in str(got.value) and "other-box" in str(got.value)
    finally:
        _clear_lease()


def test_nested_lifespans_in_one_process_share_the_lease():
    _clear_lease()
    with TestClient(app):
        assert _lease() is not None
        with TestClient(app) as inner:
            assert inner.get("/healthz").status_code == 200
            assert _lease() is not None, "the outer lifespan still owns the shared lease"
        assert _lease() is not None, "the inner shutdown must not drop the outer lease"
    assert _lease() is None
