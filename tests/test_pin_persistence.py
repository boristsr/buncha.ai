"""#396: a pin's database write never sits on the dispatch path again.

Measured on the #384 B10 sim-fleet run at `caa32d5`: 20,000 successful dispatches, zero refusals,
ledger reconciling row-for-row — and **243 of them (1.2 %) logged `pin_persist_failed`** with
`sqlite3.OperationalError: database is locked`. `PinTable.set` opened its own session inside
`_complete_success`, so every completed request became a second writer competing for SQLite's one
write slot while the request's own session was still open — #183's shape on the proxy door, except
failing soft. What is lost is durability only: the in-memory pin is set first and `get`/`holds`
read memory, so live routing was fine, while the module's promise that "pins survive a restart"
was silently false for that 1.2 %. `busy_timeout` gave no help because a WAL connection that read
on its snapshot and then writes gets `SQLITE_BUSY` straight away, without the busy handler.

These tests hold the shape of the fix: `set` writes memory and queues the row, one background
writer (`log_writer`, the same task the request log uses) persists it, a coalesced batch of
re-pins for one `(conversation_id, model)` goes out as one statement, a database that refuses a batch costs
the pin its durability but keeps it queued, and a server that is forgotten forgets what it had
queued for it. Nothing here drives an engine — the race is in the writer, and keeping it
deterministic is the point of #354's quick set.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlmodel import select
from structlog.testing import capture_logs

from buncha_ai.db import get_session_factory
from buncha_ai.models import ConnectionPin, ConnectMode, Server, User
from buncha_ai.routing.log_writer import flush_pins
from buncha_ai.routing.pins import PinTable, pin_table

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]


@pytest.fixture(autouse=True)
def _empty_pin_table():
    """The table is process-global and the DB is shared across files, so every test starts and
    ends with neither live pins nor queued rows in it."""
    pin_table.clear()
    yield
    pin_table.clear()


async def _seed_pair(tag: str) -> tuple[str, int]:
    """A conversation id and a real server to pin it to.

    The first value is a made-up conversation id, which is all `connection_pin` needs of it since #868: the
    id is a content hash the conversation registry computes, so the table holds no foreign key to it and no
    row has to exist anywhere else for a pin to be written. The server is real, because its foreign key
    survives and the tests below depend on it (`invalidate_server`, and a stale queued row being a real
    bug rather than a harmless one).
    """
    async with get_session_factory()() as session:
        admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
        assert admin is not None and admin.id is not None
        owner_id = admin.id
        server = Server(
            owner_id=owner_id, name=f"pin-server-{tag}", connect_mode=ConnectMode.direct,
            engine_url="http://127.0.0.1:1",
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return f"conv-{tag}", server.id


async def _pin_rows(conversation_id: str) -> list[ConnectionPin]:
    async with get_session_factory()() as session:
        rows = (await session.exec(
            select(ConnectionPin).where(ConnectionPin.conversation_id == conversation_id)
        )).all()
    return list(rows)


# --------------------------------------------------------------------------- the #396 race
@pytest.mark.asyncio
async def test_concurrent_same_model_completions_persist_one_pin_that_survives_a_restart():
    """The ticket's repro in miniature: a same-model batch re-pins one conversation on every
    completion, so the 200 writes the old code issued are one row. They must reach the table, and
    `load` — what a restart does — must hand the pin back."""
    conv_id, server_id = await _seed_pair("batch")
    model = f"pin-batch-{uuid.uuid4().hex[:8]}"

    async def _completion(_: int) -> None:
        # The dispatch path's half only: the request's own session was still open at this point in
        # the old code, which is the contention these tests no longer reproduce because it is gone.
        pin_table.set(conv_id, model, server_id, 600)
        await asyncio.sleep(0)  # completions interleave at their await points

    with capture_logs() as logs:
        await asyncio.gather(*(_completion(i) for i in range(200)))
        written = await pin_table.flush_pending()

    assert written == 1, f"200 re-pins of one conversation reached the table as {written} rows"
    assert [e for e in logs if e["event"] == "pin_persist_failed"] == []
    assert len(await _pin_rows(conv_id)) == 1

    pin_table.clear()  # the process going away: memory dies, the table is all that is left
    await pin_table.load()
    assert pin_table.get(conv_id, model) == server_id, "pin did not survive the restart"


@pytest.mark.asyncio
async def test_a_refreshed_pin_overwrites_its_row_instead_of_colliding_on_it():
    """The old upsert existed because concurrent completions collide on the primary key; coalescing
    must not lose that. Two servers pinned in turn for one pair leave one row naming the newest."""
    conv_id, server_a = await _seed_pair("refresh-a")
    _, server_b = await _seed_pair("refresh-b")
    model = f"pin-move-{uuid.uuid4().hex[:8]}"

    pin_table.set(conv_id, model, server_a, 600)
    assert await pin_table.flush_pending() == 1
    pin_table.set(conv_id, model, server_b, 600)
    assert await pin_table.flush_pending() == 1

    rows = await _pin_rows(conv_id)
    assert [r.server_id for r in rows] == [server_b]


@pytest.mark.asyncio
async def test_many_pins_go_out_as_one_batch():
    """Coalescing keys on the row's primary key, so a batch of distinct pins is one multi-row
    statement — which is the same reason 500 re-pins are one row."""
    conv_id, server_id = await _seed_pair("multi")
    for i in range(50):
        pin_table.set(conv_id, f"pin-many-{i}", server_id, 600)
    assert await pin_table.flush_pending() == 50
    assert len(await _pin_rows(conv_id)) == 50


# --------------------------------------------------------------------------- what a failure costs
@pytest.mark.asyncio
async def test_a_database_that_refuses_the_batch_keeps_the_rows_queued(monkeypatch):
    """The distinction the 1.2 % rate blurred: a locked database costs a pin its *durability*, not
    the pin. So the batch stays queued and the next writer's tick lands it."""
    conv_id, server_id = await _seed_pair("retry")
    model = f"pin-retry-{uuid.uuid4().hex[:8]}"
    pin_table.set(conv_id, model, server_id, 600)

    async def _locked(*_args):  # what SQLite says back on this path today
        raise RuntimeError("database is locked")

    monkeypatch.setattr(PinTable, "_upsert", _locked)
    with capture_logs() as logs:
        assert await pin_table.flush_pending() == 0

    failed = [e for e in logs if e["event"] == "pin_persist_failed"]
    assert len(failed) == 1 and failed[0]["rows"] == 1
    assert pin_table.get(conv_id, model) == server_id, "the live pin must survive a failed persist"

    monkeypatch.undo()
    assert await pin_table.flush_pending() == 1
    await pin_table.load()  # and the restart after it sees the pin
    assert pin_table.get(conv_id, model) == server_id


@pytest.mark.asyncio
async def test_a_write_queued_during_a_failed_flush_wins_over_the_queued_older_one(monkeypatch):
    """A re-queued batch is older than anything recorded while it was in flight, so `setdefault`
    must not let the stale row overwrite the fresh one."""
    conv_id, server_a = await _seed_pair("stale-a")
    _, server_b = await _seed_pair("stale-b")
    model = f"pin-stale-{uuid.uuid4().hex[:8]}"
    pin_table.set(conv_id, model, server_a, 600)

    async def _locked(*_args):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(PinTable, "_upsert", _locked)
    with capture_logs():
        await pin_table.flush_pending()
    pin_table.set(conv_id, model, server_b, 600)  # a newer completion during the outage
    monkeypatch.undo()
    assert await pin_table.flush_pending() == 1

    assert [r.server_id for r in await _pin_rows(conv_id)] == [server_b]


# --------------------------------------------------------------------------- what must not arrive
@pytest.mark.asyncio
async def test_a_server_forgotten_now_forgets_what_it_had_queued():
    """`invalidate_server` clears memory, and a row still waiting behind it would arrive after the
    server was gone — `load` at the next restart would hand the dead preference straight back."""
    conv_id, server_id = await _seed_pair("forget")
    model = f"pin-forget-{uuid.uuid4().hex[:8]}"
    pin_table.set(conv_id, model, server_id, 600)
    assert pin_table.get(conv_id, model) == server_id

    pin_table.invalidate_server(server_id)
    assert pin_table.get(conv_id, model) is None
    assert await pin_table.flush_pending() == 0
    assert await _pin_rows(conv_id) == []
    await pin_table.load()
    assert pin_table.get(conv_id, model) is None


@pytest.mark.asyncio
async def test_a_pin_that_expired_before_the_flush_is_not_written():
    """Writing a row `load` would skip and `get` would drop only accrues dead rows.

    Retention now prunes expired pins (#401), but that is the hourly backstop, not an excuse to write
    a row this process will never read: between two retention ticks it is still dead weight, and the
    writer is the only place that can decline to create it in the first place.
    """
    conv_id, server_id = await _seed_pair("expired")
    pin_table.set(conv_id, f"pin-expired-{uuid.uuid4().hex[:8]}", server_id, -1)
    assert await pin_table.flush_pending() == 0
    assert await _pin_rows(conv_id) == []


@pytest.mark.asyncio
async def test_shutdown_flushes_queued_pins():
    """The writer loop's tick is the normal path; `flush_pins` is the last one, at shutdown, and it
    must not raise — shutdown still has to reach `dispose_engine` with the engine alive."""
    conv_id, server_id = await _seed_pair("shutdown")
    model = f"pin-shutdown-{uuid.uuid4().hex[:8]}"
    pin_table.set(conv_id, model, server_id, 600)
    await flush_pins()
    assert pin_table.get(conv_id, model) == server_id
    assert [r.server_id for r in await _pin_rows(conv_id)] == [server_id]
