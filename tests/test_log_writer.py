"""#395: the log writer inserts rows as data, not as ORM objects — and the projection that makes
that safe is the thing under test.

`_drain_once` used to build one `RequestLog` per row just to insert it (py-spy: 3.5 % of the
router's CPU, in bursts). It now sends parameter sets through one compiled `INSERT`. That trades
pydantic's validation for two ways to lose data silently, and both are the shape of these tests:

* **Batch members differ.** The five enqueue sites do not carry the same fields — a refusal names
  `admission_note` and the shadow verdicts, a served row names `gap_reason`, a pre-warm row names
  neither. `executemany` compiles its statement from the **first** parameter set and discards
  columns that set did not name, without an error. So the writer projects every row onto the
  model's columns, and this test puts a refusal first in a batch with a served row behind it and
  asks that both keep their own columns. (Before the projection was written, the arm that tried
  passing the dicts through lost `key_priority` and `streamed` from the second row.)
* **Nothing validates the dict any more.** `streamed` and `ts` are NOT NULL columns whose default
  came from the model. A row that does not name them must still get `False` and a stamp — the
  column defaults, not NULL.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.models import KeyPriority, RequestLog
from llm_router.routing.log_writer import flush_logs, init_log_queue


async def _rows() -> list[RequestLog]:
    await flush_logs()
    async with get_session_factory()() as session:
        rows = (await session.exec(select(RequestLog).order_by(RequestLog.id))).all()
    return list(rows)


@pytest.fixture(autouse=True)
def _fresh_writer():
    """The queue is process-global and the `request_log` table is shared across test modules, so
    both have to start empty for a test to be able to count its own rows."""
    init_log_queue()
    asyncio.run(_clear_rows())
    yield
    init_log_queue()


async def _clear_rows() -> None:
    from sqlalchemy import delete

    async with get_session_factory()() as session:
        await session.exec(delete(RequestLog))
        await session.commit()


@pytest.mark.asyncio
async def test_a_batch_of_differently_shaped_rows_keeps_each_ones_own_columns():
    """The #395 trap: the first row of a batch must not decide the shape of the rest."""
    enqueue = _enqueue
    enqueue({"ts": datetime.now(UTC), "model_requested": "refusal", "status": 503,
             "error_class": "queue_full", "admission_note": "7:owner", "streamed": False})
    enqueue({"ts": datetime.now(UTC), "model_requested": "served", "status": 200,
             "key_priority": KeyPriority.high, "request_priority": KeyPriority.medium,
             "pin_state": "hit", "streamed": True, "latency_ms": 42})

    rows = await _rows()
    assert [r.model_requested for r in rows] == ["refusal", "served"]
    refusal, served = rows
    assert (refusal.error_class, refusal.admission_note) == ("queue_full", "7:owner")
    assert refusal.pin_state is None and refusal.latency_ms is None
    # The row that came second kept the columns the first row never named.
    assert served.key_priority == KeyPriority.high
    assert served.request_priority == KeyPriority.medium
    assert served.pin_state == "hit"
    assert served.streamed is True and served.latency_ms == 42
    assert served.error_class is None and served.admission_note is None


@pytest.mark.asyncio
async def test_a_row_that_names_nothing_still_gets_the_columns_that_cannot_be_null():
    """Validation left the row dict with the ORM: `streamed=False` and a `ts` are now the writer's
    defaults to apply, and a NULL in either would have failed the insert or poisoned the analytics."""
    _enqueue({"model_requested": "sparse", "status": 200})

    rows = await _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.model_requested == "sparse" and row.status == 200
    assert row.streamed is False, "the column default, not NULL"
    assert isinstance(row.ts, datetime) and row.ts.tzinfo is not None, "the column default, not NULL"


@pytest.mark.asyncio
async def test_every_column_the_model_has_can_be_written_by_a_queued_row():
    """The projection is built from the model, so a field added later is carried by a row that
    names it — which is what the development guide's 'add it to the row dict *and* the model'
    loop depends on. A column silently absent from `_COLUMNS` would drop it from every row."""
    named = {"model_requested": "wide", "status": 201, "model_resolved": "wide-v2",
             "virtual_profile": "acme/wide", "auth_source": "key", "client_ip": "10.0.0.1",
             "queue_wait_ms": 5, "warm_gate_ms": 7, "pin_state": "created", "model_status": "ready",
             "conversation_id": "conv-1", "conv_turn_no": 2, "conv_prefix_blocks": 1,
             "conv_chain_chars": 1234, "shadow_conv_eligible": True, "shadow_hold_ms": 900,
             "shadow_saved_ms": 120, "shadow_interrupt_id": "int-1", "flip_verdict": "displaced",
             "flip_pinned_server_id": 3, "flip_cost_ms": 900, "shadow_evict_verdict": "evict",
             "shadow_evict_model": "other", "shadow_evict_cost_ms": 800,
             "shadow_evict_saved_ms": 1200, "shadow_evict_waiters": 2, "backlog_verdict": "batch",
             "warm_wait_verdict": "wait-cheaper", "warm_wait_spared_server_id": 4,
             "warm_wait_ms": 1000, "warm_wait_cost_ms": 3200, "warm_wait_drain_measured": False}
    _enqueue({"ts": datetime.now(UTC), "streamed": False, **named})

    rows = await _rows()
    assert len(rows) == 1
    row = rows[0]
    missing = [name for name, value in named.items() if getattr(row, name) != value]
    assert missing == [], f"queued a value the writer dropped: {missing}"


def _enqueue(row: dict) -> None:
    from llm_router.routing.log_writer import enqueue_log

    enqueue_log(row)
