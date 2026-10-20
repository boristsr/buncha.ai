"""#128: unbounded ``backoff_attempt`` growth must never reach the float ceiling.

A permanently disabled (or tunnel-down) server is advanced every health cycle, and the old
``advance_backoff`` grew ``backoff_attempt`` without limit — past ~1024 the doubling inside
``backoff_delay`` raised ``OverflowError: int too large to convert to float``, which aborted the
whole cycle and silently stopped health checking for every server. The fix has three parts, all
regression-tested here: the delay arithmetic saturates at ``backoff_max_s``, the persisted attempt
is clamped to the crossover where the delay already equals the cap (so poisoned rows self-heal),
and a raising row can no longer take the rest of the fleet's health checking down with it.
"""
from __future__ import annotations

import asyncio
import uuid

from llm_router import models
from llm_router.config import get_settings
from llm_router.db import get_engine, get_session_factory
from llm_router.models import ConnectMode, Server, ServerStatus, User
from llm_router.monitor import health
from llm_router.monitor.health import clear_health_state, failure_count, health_check_cycle
from llm_router.proxy.backoff import (
    _attempt_ceiling,
    advance_backoff,
    backoff_delay,
    record_probe_failure,
    retry_after_seconds,
)
from llm_router.security import hash_password


def _ensure_tables() -> None:
    async def _go() -> None:
        engine = get_engine()
        async with engine.begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)

    asyncio.run(_go())


def _seed_server(*, backoff_attempt: int = 0, enabled: bool = True) -> Server:
    name = f"bo-{uuid.uuid4().hex[:8]}"

    async def _go() -> Server:
        factory = get_session_factory()
        async with factory() as session:
            owner = User(username=f"own{uuid.uuid4().hex[:8]}", password_hash=hash_password("owner-pass-123"))
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            server = Server(
                owner_id=owner.id, name=name, connect_mode=ConnectMode.direct,
                engine_url="http://127.0.0.1:1", status=ServerStatus.online,
                enabled=enabled, backoff_attempt=backoff_attempt,
            )
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return server

    return asyncio.run(_go())


def _reload(server_id: int) -> Server:
    async def _go() -> Server:
        factory = get_session_factory()
        async with factory() as session:
            server = await session.get(Server, server_id)
            assert server is not None
            return server

    return asyncio.run(_go())


def _ceiling() -> int:
    s = get_settings()
    return _attempt_ceiling(s.backoff_base_s, s.backoff_max_s)


# --------------------------------------------------------------------------- delay saturation

def test_backoff_delay_saturates_at_the_cap_instead_of_overflowing() -> None:
    """The direct #128 regression: attempts past the crossover return the cap, not an exception.

    The old code raised ``OverflowError: int too large to convert to float`` once ``2 ** attempt``
    crossed the float ceiling (~1024 — the exact value a live disabled server reached); 10**100 is
    far past that boundary.
    """
    _ensure_tables()
    s = get_settings()
    assert backoff_delay(1) == s.backoff_base_s
    assert backoff_delay(2) == 2 * s.backoff_base_s

    ceiling = _ceiling()
    assert ceiling >= 1
    # Growth is monotone up to the cap, then flat: the crossover is where the cap first hits.
    if ceiling > 1:
        assert backoff_delay(ceiling - 1) < s.backoff_max_s
    assert backoff_delay(ceiling) == s.backoff_max_s
    assert backoff_delay(ceiling + 1) == s.backoff_max_s

    # The values that used to kill the health loop.
    assert backoff_delay(1024) == s.backoff_max_s
    assert backoff_delay(10**100) == s.backoff_max_s


# --------------------------------------------------------------------------- bounded persistence

def test_advance_backoff_clamps_the_persisted_attempt() -> None:
    """A row poisoned by the old code (attempt=1024) self-heals and never re-grows past the cap."""
    _ensure_tables()
    server = _seed_server(backoff_attempt=1024)
    ceiling = _ceiling()
    s = get_settings()

    async def _go() -> None:
        await advance_backoff(server.id)

    asyncio.run(_go())
    row = _reload(server.id)
    assert row.backoff_attempt == ceiling  # healed: 1024 -> crossover, not 1025 -> OverflowError
    assert row.backoff_until is not None
    assert backoff_delay(row.backoff_attempt) == s.backoff_max_s

    # Repeated advances (the disabled-server steady state) stay pinned at the ceiling forever.
    async def _go_again() -> None:
        for _ in range(200):
            await advance_backoff(server.id)

    asyncio.run(_go_again())
    row = _reload(server.id)
    assert row.backoff_attempt == ceiling
    # The user-facing Retry-After is finite and at the cap — semantics unchanged by the clamp,
    # and the app's own remaining-time arithmetic runs on the healed row without raising.
    assert 1 <= retry_after_seconds(row) <= int(s.backoff_max_s)


def test_record_probe_failure_clamps_a_huge_attempt() -> None:
    """The probed-server path clamps too: a long-lived failing process cannot overflow either."""
    _ensure_tables()
    server = _seed_server()
    ceiling = _ceiling()

    async def _go() -> None:
        await record_probe_failure(server.id, 10_000)  # old code: OverflowError before the write

    asyncio.run(_go())
    row = _reload(server.id)
    assert row.backoff_attempt == ceiling
    assert row.backoff_until is not None
    assert backoff_delay(row.backoff_attempt) == get_settings().backoff_max_s
    assert 1 <= retry_after_seconds(row) <= int(get_settings().backoff_max_s)


# --------------------------------------------------------------------------- cycle containment

def test_health_cycle_survives_one_raising_row(monkeypatch) -> None:
    """Defense in depth: a row that raises mid-cycle must not stop the probes after it.

    Under the old loop a raising row aborted the iteration, so every server ordered after it kept
    stale statuses and stale backoff forever. Here server A raises, server B is still probed and
    its failure recorded, and the cycle returns normally.
    """
    _ensure_tables()
    clear_health_state()
    try:
        a = _seed_server()
        b = _seed_server()
        probed: list[int] = []

        async def fake_discover(server_id: int) -> bool:
            probed.append(server_id)
            if server_id == a.id:
                raise RuntimeError("poisoned row")
            return False  # B probes down, but cleanly

        monkeypatch.setattr(health, "discover_server", fake_discover)
        asyncio.run(health_check_cycle())  # must not raise

        assert a.id in probed and b.id in probed  # the loop continued past the raising row
        assert failure_count(b.id) == 1  # B's failure bookkeeping still happened
        assert failure_count(a.id) == 0  # the raising row is not counted as a probe failure
        row = _reload(b.id)
        assert row.backoff_attempt == 1  # B's backoff was persisted despite A blowing up
    finally:
        clear_health_state()
