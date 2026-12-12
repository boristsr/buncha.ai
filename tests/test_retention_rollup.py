"""#716: the days the retention purge deletes are summed before they go.

`request_log_retention_days` used to bound the database by deleting it, so a router that kept 30 days
answered "what did this fleet serve last quarter" with nothing. These tests check the four things the
roll-up has to get right, none of which the raw window can tell you:

* a pruned day still reports its volume, errors, tokens and waits;
* a day cut in half by a moving cutoff **adds** to its summary rather than overwriting it — the cutoff
  slides by the hour while a day is 24 hours wide, so this is the ordinary case, not an edge;
* a day with no machine named is ONE summary row across runs, because SQLite treats NULLs as distinct
  inside a unique index and a NULL key would grow a new row every pass;
* a mean is absent when nothing was measured, and the admin-only route is the only reader.

Every test seeds its own model name. The fold is a fleet-wide grouping, and a shared suite database
holds other files' rows, so a count asserted against a model nobody else uses is the only count this
file can state exactly.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Integer, delete
from sqlmodel import select

from buncha_ai.config import get_settings
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    NO_MACHINE_SERVER_ID,
    ConnectMode,
    RequestDayStats,
    RequestLog,
    Server,
    User,
    utcnow,
)
from buncha_ai.monitor import analytics
from buncha_ai.monitor.retention import prune_expired, roll_up_requests
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]
USER_PASS = "passw0rd123"


def _run(coro):
    return asyncio.run(coro)


def _model(tag: str) -> str:
    return f"rollup-{tag}-{uuid.uuid4().hex[:8]}"


async def _account(username: str, *, admin: bool) -> int:
    factory = get_session_factory()
    async with factory() as session:
        user = User(username=username, password_hash=hash_password(
            ADMIN_PASS if admin else USER_PASS), is_admin=admin)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return int(user.id)


async def _machine(owner_id: int) -> int:
    factory = get_session_factory()
    async with factory() as session:
        server = Server(name=f"rollup-{uuid.uuid4().hex[:8]}", owner_id=owner_id,
                        connect_mode=ConnectMode.direct, engine_url="http://127.0.0.1:9/v1",
                        max_concurrent=1)
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return int(server.id)


def _seed(model: str, rows: list[dict]) -> None:
    """Insert request rows exactly as given, so the timestamps are the test's, not the clock's."""
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            for r in rows:
                fields = {"model_requested": model, "model_resolved": model,
                          "status": 200, "server_id": None}
                fields.update(r)
                session.add(RequestLog(**fields))
            await session.commit()
    _run(_go())


def _fold(cutoff):
    """Roll up, then delete what was rolled up — the order and transaction `prune_expired` uses."""
    async def _go() -> None:
        factory = get_session_factory()
        async with factory() as session:
            await roll_up_requests(session, cutoff)
            await session.exec(delete(RequestLog).where(RequestLog.ts < cutoff))
            await session.commit()
    _run(_go())


def _raw(model: str) -> list[RequestLog]:
    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(select(RequestLog).where(
                RequestLog.model_requested == model))).all()
    return _run(_go())


def _summary(day: str, model: str, server_id: int | None = None) -> list[RequestDayStats]:
    conds = [RequestDayStats.day == day, RequestDayStats.model == model]
    if server_id is not None:
        conds.append(RequestDayStats.server_id == server_id)

    async def _go():
        factory = get_session_factory()
        async with factory() as session:
            return (await session.exec(
                select(RequestDayStats).where(*conds)
                .order_by(RequestDayStats.server_id)
            )).all()
    return _run(_go())


def _login(client: TestClient, username: str, password: str) -> None:
    client.get("/login")
    r = client.post("/login", data={"username": username, "password": password,
                                    "csrf_token": client.cookies.get("lr_csrf")},
                    follow_redirects=False)
    assert r.status_code == 303, r.text


def test_a_purged_day_keeps_its_volume_errors_tokens_and_waits(monkeypatch):
    """The retention job's delete is now preceded by a fold, so the day is readable without its rows."""
    uid = _run(_account(f"rollup-owner-{uuid.uuid4().hex[:8]}", admin=True))
    sid = _run(_machine(uid))
    model = _model("fold")
    now = utcnow()
    old = now - timedelta(days=40)
    recent = now - timedelta(days=1)

    # 2 served rows with measured waits and tokens, 1 client error, 1 engine failure, 1 refusal the
    # router answered before it named a machine.
    _seed(model, [
        {"ts": old, "server_id": sid, "status": 200, "latency_ms": 900, "ttft_ms": 300,
         "prompt_tokens": 100, "completion_tokens": 40, "cached_tokens": 25,
         "queue_wait_ms": 1_500, "streamed": True},
        {"ts": old + timedelta(minutes=5), "server_id": sid, "status": 200, "latency_ms": 100,
         "prompt_tokens": 60, "completion_tokens": 10, "queue_wait_ms": None},
        {"ts": old + timedelta(minutes=9), "server_id": sid, "status": 400, "latency_ms": 10},
        {"ts": old + timedelta(minutes=12), "server_id": sid, "status": 503,
         "error_class": "server_offline", "latency_ms": 20},
        {"ts": old + timedelta(minutes=20), "server_id": None, "status": 503,
         "error_class": "queue_full", "latency_ms": None},
        {"ts": recent, "server_id": sid, "status": 200, "latency_ms": 50, "prompt_tokens": 5},
    ])
    monkeypatch.setattr(get_settings(), "request_log_retention_days", 30)

    counts = _run(prune_expired())
    assert counts["request_day_rows"] >= 5
    assert counts["request_day_stats"] >= 2
    assert len(_raw(model)) == 1, "the aged rows go and the recent row stays"

    day = old.strftime("%Y-%m-%d")
    machine = _summary(day, model, server_id=sid)
    assert len(machine) == 1
    r = machine[0]
    assert (r.requests, r.succeeded, r.client_error, r.server_error) == (4, 2, 1, 1)
    assert r.streamed == 1
    assert (r.prompt_tokens, r.completion_tokens, r.cached_tokens) == (160, 50, 25)
    assert (r.latency_ms_sum, r.latency_ms_count) == (1_030, 4)
    assert (r.ttft_ms_sum, r.ttft_ms_count) == (300, 1)
    assert (r.queue_wait_ms_sum, r.queue_wait_ms_count) == (1_500, 1)

    door = _summary(day, model, server_id=NO_MACHINE_SERVER_ID)
    assert len(door) == 1, "the machine-less rows fold into the sentinel row, not into the machine's"
    assert door[0].requests >= 1 and door[0].server_error >= 1
    assert door[0].latency_ms_count == 0


def test_a_day_the_cutoff_splits_adds_rather_than_overwrites():
    """The cutoff slides hourly, so a day is normally folded in pieces. Each piece lands on top."""
    uid = _run(_account(f"rollup-split-{uuid.uuid4().hex[:8]}", admin=True))
    sid = _run(_machine(uid))
    model = _model("split")
    noon = utcnow().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=6)
    early = noon.replace(hour=2, minute=30)
    late = noon.replace(hour=21, minute=30)
    assert early.strftime("%Y-%m-%d") == late.strftime("%Y-%m-%d")

    _seed(model, [
        {"ts": early, "server_id": sid, "latency_ms": 200, "prompt_tokens": 10},
        {"ts": late, "server_id": sid, "latency_ms": 800, "prompt_tokens": 30},
    ])

    _fold(noon)
    first = _summary(early.strftime("%Y-%m-%d"), model, server_id=sid)
    assert len(first) == 1 and first[0].requests == 1
    assert (first[0].latency_ms_sum, first[0].prompt_tokens) == (200, 10)

    _fold(noon + timedelta(days=1))
    both = _summary(early.strftime("%Y-%m-%d"), model, server_id=sid)
    assert len(both) == 1, "one row per day and machine, however many passes folded it"
    assert both[0].requests == 2
    assert (both[0].latency_ms_sum, both[0].latency_ms_count) == (1_000, 2)
    assert (both[0].prompt_tokens, both[0].completion_tokens) == (40, 0)


def test_a_day_with_no_machine_named_is_one_row_across_runs():
    """SQLite treats NULLs as distinct in a unique index, so the sentinel is what makes this one row."""
    uid = _run(_account(f"rollup-door-{uuid.uuid4().hex[:8]}", admin=True))
    _run(_machine(uid))
    model = _model("door")
    now = utcnow()
    day_a = (now - timedelta(days=12)).replace(hour=3, minute=0, second=0, microsecond=0)
    day_b = (now - timedelta(days=11)).replace(hour=3, minute=0, second=0, microsecond=0)

    _seed(model, [{"ts": day_a, "status": 503, "error_class": "queue_full"}])
    _fold(day_a + timedelta(hours=1))
    assert len(_summary(day_a.strftime("%Y-%m-%d"), model,
                        server_id=NO_MACHINE_SERVER_ID)) == 1

    _seed(model, [{"ts": day_b, "status": 429, "error_class": "rate_limit_error"}])
    _fold(day_b + timedelta(hours=1))

    # Two passes over each day's cutoff: neither grew a second row for the same (day, sentinel, model).
    _fold(day_a + timedelta(hours=2))
    _fold(day_b + timedelta(hours=2))
    assert len(_summary(day_a.strftime("%Y-%m-%d"), model,
                        server_id=NO_MACHINE_SERVER_ID)) == 1
    assert len(_summary(day_b.strftime("%Y-%m-%d"), model,
                        server_id=NO_MACHINE_SERVER_ID)) == 1


def test_a_day_that_measured_no_wait_reports_no_mean():
    """#66 on a roll-up: `0` would claim every request of that day was admitted immediately."""
    uid = _run(_account(f"rollup-null-{uuid.uuid4().hex[:8]}", admin=True))
    sid = _run(_machine(uid))
    model = _model("null")
    ts = (utcnow() - timedelta(days=9)).replace(hour=4, minute=0, second=0, microsecond=0)
    _seed(model, [{"ts": ts, "server_id": sid, "latency_ms": 40}])
    _fold(ts + timedelta(hours=1))

    async def _read() -> list[dict]:
        factory = get_session_factory()
        async with factory() as session:
            return await analytics.daily_history(session, days=30)
    rows = [r for r in _run(_read()) if r["model"] == model]
    assert len(rows) == 1
    assert rows[0]["requests"] == 1
    assert rows[0]["latency_ms"] == {"sum": 40, "count": 1, "avg": 40.0}
    assert rows[0]["queue_wait_ms"] == {"sum": 0, "count": 0, "avg": None}
    assert rows[0]["residency_wait_ms"] == {"sum": 0, "count": 0, "avg": None}
    assert rows[0]["server_named"] is True


def test_the_history_route_reads_days_the_window_cannot(monkeypatch):
    """A day older than retention is in the summary table and nowhere else, and admins read it."""
    uid = _run(_account(f"rollup-route-{uuid.uuid4().hex[:8]}", admin=True))
    sid = _run(_machine(uid))
    model = _model("route")
    old = (utcnow() - timedelta(days=45)).replace(hour=6, minute=0, second=0, microsecond=0)
    _seed(model, [{"ts": old, "server_id": sid, "status": 200, "latency_ms": 500,
                   "prompt_tokens": 12, "completion_tokens": 7}])
    monkeypatch.setattr(get_settings(), "request_log_retention_days", 30)
    _run(prune_expired())
    assert _raw(model) == []

    with TestClient(app) as client:
        _login(client, ADMIN_USER, ADMIN_PASS)
        r = client.get("/admin/api/v1/analytics/history",
                       params={"days": 90, "server_id": sid, "model": model})
        assert r.status_code == 200
        rows = r.json()
        assert len(rows) == 1 and rows[0]["day"] == old.strftime("%Y-%m-%d")
        assert rows[0]["requests"] == 1
        assert rows[0]["prompt_tokens"] == 12
        assert rows[0]["latency_ms"]["avg"] == 500.0

        # The raw window's own answer for that day is empty: this route is the only source.
        raw = client.get("/admin/api/v1/analytics/requests", params={
            "from": old.strftime("%Y-%m-%dT%H:%M"),
            "to": (old + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"),
            "limit": 500,
        })
        assert raw.status_code == 200
        assert not [x for x in raw.json() if x.get("model_resolved") == model]

        # A non-admin cannot read fleet totals: the table has no account column to scope by.
        stranger = f"rollup-stranger-{uuid.uuid4().hex[:8]}"
        _run(_account(stranger, admin=False))
        with TestClient(app) as other:
            _login(other, stranger, USER_PASS)
            assert other.get("/admin/api/v1/analytics/history").status_code == 403


def test_the_route_refuses_a_nonsense_period():
    with TestClient(app) as client:
        _login(client, ADMIN_USER, ADMIN_PASS)
        assert client.get("/admin/api/v1/analytics/history", params={"days": 0}).status_code == 422
        assert client.get("/admin/api/v1/analytics/history",
                          params={"days": 90, "limit": 9999}).status_code == 422


@pytest.mark.parametrize("name", ["requests", "succeeded", "client_error", "server_error",
                                  "prompt_tokens", "completion_tokens", "latency_ms_sum",
                                  "queue_wait_ms_sum"])
def test_every_figure_is_a_sum_or_a_count_never_a_mean(name: str):
    """The table's shape is the reason a re-fold is safe: means cannot be added, sums can."""
    column = RequestDayStats.__table__.columns[name]
    assert isinstance(column.type, Integer), f"{name} must be an integer sum or count"
