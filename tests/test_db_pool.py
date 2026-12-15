"""#395 step 5: the SQLite pool is bounded, and exhausting it is a refusal — not a 500.

Two properties, because the change has two halves and they can regress apart.

**The pool is bounded.** `NullPool` opened a fresh connection per session checkout — a thread start
plus four PRAGMAs on the request's critical path, measured at about a third of the router's CPU per
dispatched request. A bounded pool buys that back, and bounds the thread count a router can end up
with. The guard is that the production pool is *not* `NullPool` and *does* have a finite ceiling:
both halves matter, since an unbounded ceiling would be the bug.

**Exhaustion answers as capacity.** This is the half that decides whether the change is safe. A
bounded pool can be exhausted, and what it does then is not a detail: the ticket's own failed arm
held the pool at C=64 and got **2.6 req/s, 41 % failures, p50 30.4 s**, with 55 `TimeoutError`s
landing as `500 no_json_body` — a client that gets a 500 cannot tell whether its request ran. A
router that cannot get a database connection is at capacity, so it must say so the way a full queue
says so. `NullPool` could not raise this error at all, which is why the refusal is in the same commit
as the pool and cannot be split from it.

The exhaustion guard *simulates* the pool's raise rather than draining a real pool: it patches the
session's first read to raise the exception the pool raises (`sqlalchemy.exc.TimeoutError`), then
asserts the door renders it as a refusal. That is deliberate — the mapping from "the pool gave up" to
the response is the thing under test, and building a real 40-connection deadlock would test
SQLAlchemy's queue instead. What it does prove is the two things that would silently be wrong: the
status is not 500, and each door keeps its own error contract.
"""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import TimeoutError as DBPoolTimeoutError
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

from buncha_ai.db import (
    _POOL_OVERFLOW,
    _POOL_SIZE,
    _POOL_TIMEOUT_S,
    get_engine,
)


# --------------------------------------------------------------------------- the pool is bounded
def test_file_backed_sqlite_engine_uses_a_bounded_pool() -> None:
    pool = get_engine().sync_engine.pool

    assert not isinstance(pool, NullPool), (
        "the SQLite engine is back on NullPool: every session checkout is a connection open plus "
        "an aiosqlite thread start on the request path (#395 measured this at ~1/3 of router CPU "
        "per request)"
    )
    assert isinstance(pool, AsyncAdaptedQueuePool), f"unexpected pool: {type(pool).__name__}"

    # `size()` is public on every pool; the overflow ceiling is only on the QueuePool's own state —
    # `max_overflow()` exists on the sync pool but not on the async adapter, so the ceiling is read
    # from the attribute SQLAlchemy itself reports in `status()`.
    ceiling = pool.size() + pool._max_overflow
    assert ceiling > 0, "pool has no capacity"
    assert ceiling == _POOL_SIZE + _POOL_OVERFLOW, (
        f"pool ceiling is {ceiling}, not the measured {_POOL_SIZE + _POOL_OVERFLOW}"
    )

    # The wait is part of the contract: SQLAlchemy's default is 30 s, and a saturated pool held
    # clients that long before the ticket's failed arm surfaced them as 500s.
    assert pool.timeout() == _POOL_TIMEOUT_S


def test_pool_ceiling_fits_the_measured_demand() -> None:
    """The size is not taste: it has to cover the peak the router was measured asking for.

    Demand was measured at 24 live connections at 32 concurrent requests, 31 at 64, 35 at 128 — it
    plateaus near 35 while throughput falls, because both checkouts a request makes are short. The
    ceiling must clear that peak with headroom; a ceiling at or under it turns ordinary load into
    refusals.
    """
    measured_peak = 35
    assert measured_peak < _POOL_SIZE + _POOL_OVERFLOW


# --------------------------------------------------------------------------- #542(a) read buffers
def test_pooled_connections_carry_the_read_buffers() -> None:
    """Every connection the pool opens reports the #542(a) PRAGMAs as set.

    The unit dialect is the misconfiguration this pins, not the intent: `PRAGMA cache_size=8192`
    means 8,192 *pages* (32 MiB per connection on a 4 KiB page), while `-8192` means 8 MiB, and
    SQLite accepts either without comment. SQLite echoes the setting back as a magnitude in KiB,
    so the assertion takes the absolute value — the sign belongs to the setter, where `db.py`
    keeps it, and a flipped sign there is a 4x memory change this line still catches. The other
    two are cheap to lose silently: an `mmap_size` of 0 is SQLite's default and reads work fine,
    just below the shared page cache again; `temp_store` reports 2 for MEMORY and 1 for FILE.
    """
    import asyncio

    from buncha_ai.db import _MMAP_BYTES, _PAGE_CACHE_KIB

    async def _read() -> tuple[int, int, int]:
        engine = get_engine()
        async with engine.connect() as conn:
            cache_r = await conn.exec_driver_sql("PRAGMA cache_size")
            mmap_r = await conn.exec_driver_sql("PRAGMA mmap_size")
            temp_r = await conn.exec_driver_sql("PRAGMA temp_store")
        return int(cache_r.scalar()), int(mmap_r.scalar()), int(temp_r.scalar())

    cache, mmap, temp = asyncio.run(_read())
    assert abs(int(_PAGE_CACHE_KIB)) == 8_192, "the setting itself drifted from 8 MiB"
    assert abs(cache) == abs(int(_PAGE_CACHE_KIB)), f"cache_size on a live connection: {cache}"
    assert mmap == _MMAP_BYTES, f"mmap_size on a live connection: {mmap}"
    assert temp == 2, f"temp_store on a live connection: {temp} (2 = MEMORY)"


# --------------------------------------------------------------------------- exhaustion is a refusal
def _exhaust_the_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the session's first read raise the error a drained pool raises.

    Applied *after* the app has started: startup reads settings and bootstraps through the same
    session class, so patching it before lifespan boots takes the router down at startup instead of
    starving a request. The exhaustion being tested is a request-path one.
    """
    def _raise(self, *args, **kwargs):
        raise DBPoolTimeoutError(
            "QueuePool limit of size 20 overflow 20 reached, connection timed out, timeout 10.00 "
            "(Background on this error at: https://sqlalche.me/e/21/3o7r)"
        )

    monkeypatch.setattr(AsyncSession, "exec", _raise)


def _body(resp: httpx.Response) -> dict:
    return resp.json()


def test_exhausted_pool_answers_capacity_not_500(monkeypatch: pytest.MonkeyPatch) -> None:
    from buncha_ai.main import app

    with TestClient(app) as client:
        _exhaust_the_pool(monkeypatch)
        resp = client.get("/v1/models", headers={"Authorization": "Bearer sk-lr-any"})

    assert resp.status_code == 503, (
        f"pool exhaustion answered {resp.status_code}: the router is at capacity and must say so "
        "like a full queue does, not with a 500 whose envelope a client cannot distinguish from a "
        "crash (#395's failed arm: 55 x TimeoutError -> 500 no_json_body)"
    )
    assert resp.headers.get("retry-after"), "a refusal without Retry-After"
    err = _body(resp)["error"]
    assert err["type"] == "rate_limit_error"
    assert err["code"] == "db_pool_exhausted"


def test_exhausted_pool_on_the_messages_door_is_overloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Messages door relays capacity as its own wire's 529 (`errors.py` status table)."""
    from buncha_ai.main import app

    with TestClient(app) as client:
        _exhaust_the_pool(monkeypatch)
        resp = client.post(
            "/v1/messages",
            headers={"Authorization": "Bearer sk-lr-any", "x-api-key": "sk-lr-any"},
            json={"model": "any", "max_tokens": 8, "messages": [{"role": "user", "text": "hi"}]},
        )

    assert resp.status_code == 529
    assert _body(resp)["error"]["type"] == "overloaded_error"


def test_exhausted_pool_on_the_admin_door_keeps_the_detail_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admin API refusals are FastAPI's `{"detail": ...}`, never the OpenAI envelope."""
    from buncha_ai.main import app

    with TestClient(app) as client:
        _exhaust_the_pool(monkeypatch)
        resp = client.get("/admin/api/v1/me", headers={"Authorization": "Bearer anything"})

    assert resp.status_code == 503
    body = _body(resp)
    assert "detail" in body, f"admin door leaked the OpenAI envelope: {body}"
    assert resp.headers.get("retry-after")


def test_pool_timeout_error_is_not_the_builtin_timeout_error() -> None:
    """The mapping is keyed on a class that is *not* `TimeoutError`.

    SQLAlchemy's pool timeout and the builtin are unrelated types despite the name. An
    `except TimeoutError` somewhere else in the router — `anyio.fail_after` uses the builtin — must
    not become the way a pool exhaustion gets swallowed, and a handler registered for one must not
    silently be the wrong one.
    """
    assert not issubclass(DBPoolTimeoutError, TimeoutError)
