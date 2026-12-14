"""#603: the digest's percentile reads leave the event loop, and the two executors say one number.

The ruling of 2026-12-13 (option 2) moved the digest's exact quantiles to a read-only SQLite connection
in a worker thread, because each percentile sorts the whole window — no millisecond column on
`requestlog` is indexed — and a 30-day window measured 8.9 s of event loop on a 441,712-row ledger. The
ruling names its own guard: *"a test proving the two paths agree on the same window, or the digest drifts
from the Analytics page silently."* That is what this file is for, plus the properties the thread move is
supposed to buy and the one it must never gain:

* the raw-cursor path and the session path produce the same figures, for every population the digest
  reads and for an empty one — and for the whole digest, not only the moved reads;
* the reads really run on a worker thread, not on the loop that serves inference;
* the connection cannot write, and a database that is not a file is never read this way.
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import types
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlmodel import select

from buncha_ai import db, models
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.models import QUEUE_FULL_CLASS, RequestLog, Server, ServerStatus, User, utcnow
from buncha_ai.monitor import analytics
from buncha_ai.monitor import ledger_reader as reader_module
from buncha_ai.monitor.ledger_reader import LedgerReader, database_file, ledger_reader
from buncha_ai.routing.lease import VERDICT_GRANTED, VERDICT_ROTATION
from buncha_ai.security import hash_password

ADMIN_USER = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"]
ADMIN_PASS = os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"]

_TAG = uuid.uuid4().hex[:10]
MODEL = f"offloop-{_TAG}"          # every row here asks for this one name, so the window is this test's
SERVER = f"offloop-srv-{_TAG}"


def _ensure_admin() -> int:
    async def _go() -> int:
        async with get_engine().begin() as conn:
            await conn.run_sync(models.SQLModel.metadata.create_all)
        factory = get_session_factory()
        async with factory() as session:
            admin = (await session.exec(select(User).where(User.username == ADMIN_USER))).first()
            if admin is None:
                admin = User(username=ADMIN_USER, password_hash=hash_password(ADMIN_PASS),
                             is_admin=True)
                session.add(admin)
                await session.commit()
                await session.refresh(admin)
            return admin.id

    return asyncio.run(_go())


def _seed() -> dict:
    """One server and a ledger whose waits, loads and lease ages are all distinct values.

    The shapes are chosen so a percentile cannot be a coincidence:

    * seven served rows carrying a queue wait — 5, 50, 500, 5,000 and 40,000 ms plus two more at 10 ms
      (the cold-load rows below), so `p50` is 50 ms and `p99` is 40,000 ms rather than the maximum;
    * three refusals that waited the 600,000 ms ceiling #409 ships, null-server (#133);
    * two served rows whose warm gate found the model resident (`warm_gate_ms` 0) and two that paid
      1,200 ms and 9,000 ms — the load population is the two that paid, and `p50` of two rows is the
      lower one (`round(0.5)` is 0), which is the arithmetic a reader would otherwise guess wrong;
    * two lease `rotation` rows aged 0 and 2,500 ms, and one `granted` row carrying a hold and a wait.

    An empty window is covered by a separate test rather than by a row here.
    """
    admin_id = _ensure_admin()

    async def _go() -> dict:
        factory = get_session_factory()
        async with factory() as session:
            srv = Server(owner_id=admin_id, name=SERVER, engine_url="http://127.0.0.1:9/",
                         status=ServerStatus.online)
            session.add(srv)
            await session.commit()
            await session.refresh(srv)
            server_id = srv.id

            for wait in (5, 50, 500, 5_000, 40_000):
                session.add(RequestLog(model_requested=MODEL, status=200, server_id=server_id,
                                       queue_wait_ms=wait, warm_gate_ms=0, model_status="ready",
                                       completion_tokens=7))
            for _ in range(3):
                session.add(RequestLog(model_requested=MODEL, status=503, error_class=QUEUE_FULL_CLASS,
                                       queue_wait_ms=600_000))
            for gate in (1_200, 9_000):
                session.add(RequestLog(model_requested=MODEL, status=200, server_id=server_id,
                                       queue_wait_ms=10, warm_gate_ms=gate, model_status="loading",
                                       completion_tokens=3))
            for age in (0, 2_500):
                session.add(RequestLog(model_requested=MODEL, status=200, server_id=server_id,
                                       shadow_lease_verdict=VERDICT_ROTATION,
                                       shadow_lease_age_ms=age))
            session.add(RequestLog(model_requested=MODEL, status=200, server_id=server_id,
                                   shadow_lease_verdict=VERDICT_GRANTED, shadow_lease_hold_ms=1_500,
                                   shadow_lease_wait_ms=900, shadow_lease_waiters=2))
            await session.commit()
        return {"server_id": server_id}

    return asyncio.run(_go())


_SINCE = utcnow() - timedelta(hours=24)


@pytest.fixture(autouse=True, scope="module")
def _ledger() -> dict:
    """Seed once per module, and only after conftest's module isolation has wiped the schema.

    Seeding at import time writes rows and then watches `_isolate_module` drop the tables: that fixture
    is what makes a module standalone (#148) and it runs after the module is imported.
    """
    return _seed()

def _conds() -> list:
    """The digest's own admin scope, narrowed to this module's rows only."""
    return [*analytics._window([], _SINCE, None), RequestLog.model_requested == MODEL]


def _both_ways(build: dict) -> tuple[dict, dict]:
    """One distribution read twice: on the session, and on the reader."""
    async def _go() -> tuple[dict, dict]:
        factory = get_session_factory()
        async with factory() as session:
            on_loop = await analytics._distribution(db=session, **build)
            on_thread = await analytics._distribution(db=session, **build, reader=ledger_reader())
        return on_loop, on_thread

    return asyncio.run(_go())


def test_the_database_this_suite_reads_is_a_file() -> None:
    """The premise the reader needs: a file to open read-only.

    An in-memory database would make every agreement assertion below vacuous — `ledger_reader()` would
    return `None` and both paths would be the same path. This is the guard against that silent no-op.
    """
    path = database_file()
    assert path is not None and Path(path).is_file(), get_engine().url


@pytest.mark.parametrize("label,build", [
    ("queue wait, every row in the window",
     {"column": RequestLog.queue_wait_ms, "conds": _conds()}),
    ("queue wait, served rows only",
     {"column": RequestLog.queue_wait_ms, "conds": _conds(), "extra": [analytics._SERVED_ROWS]}),
    ("queue wait, refusal rows only, no quantiles asked",
     {"column": RequestLog.queue_wait_ms, "conds": _conds(),
      "extra": [analytics._ADMISSION_ROWS], "quantiles": ()}),
    ("warm gate, the rows that paid for a load",
     {"column": RequestLog.warm_gate_ms, "conds": _conds(),
      "extra": [analytics._SERVED_ROWS, RequestLog.warm_gate_ms > 0]}),
    ("lease rotation ages",
     {"column": RequestLog.shadow_lease_age_ms, "conds": _conds(),
      "extra": [RequestLog.shadow_lease_verdict == VERDICT_ROTATION]}),
])
def test_two_executors_agree_for_every_population_the_digest_reads(label: str, build: dict) -> None:
    """The ruling's guard, per population: same count, same mean, same max, same exact percentiles.

    The figures are asserted against the seed as well as against each other, because agreement between
    two readings of the same wrong thing is still agreement: this seed's served waits make `p50` 50 ms,
    so a wrong offset or index formula fails loudly rather than matching itself.
    """
    on_loop, on_thread = _both_ways(build)
    assert on_thread == on_loop, f"{label}: {on_loop} != {on_thread}"
    assert on_loop["rows"] > 0, f"{label}: the seed wrote nothing this population covers"
    assert on_loop["max_ms"] is not None


def test_the_served_wait_percentiles_are_the_ones_the_seed_means() -> None:
    """Exactness survives the move: `p50` is the middle served wait, not the largest."""
    on_loop, on_thread = _both_ways({"column": RequestLog.queue_wait_ms, "conds": _conds(),
                                     "extra": [analytics._SERVED_ROWS]})
    assert on_loop == {"rows": 7, "avg_ms": 6510.7, "max_ms": 40_000,
                       "p50_ms": 50, "p90_ms": 5_000, "p99_ms": 40_000}, on_loop
    assert on_thread == on_loop


def test_a_load_distribution_takes_its_median_from_the_two_rows_that_paid() -> None:
    """`p50` of two rows is the lower of them — the rounding the digest promises, kept off-loop."""
    on_loop, on_thread = _both_ways({"column": RequestLog.warm_gate_ms, "conds": _conds(),
                                     "extra": [analytics._SERVED_ROWS, RequestLog.warm_gate_ms > 0]})
    assert on_loop == {"rows": 2, "avg_ms": 5100.0, "max_ms": 9_000,
                       "p50_ms": 1_200, "p90_ms": 9_000, "p99_ms": 9_000}, on_loop
    assert on_thread == on_loop


def test_an_empty_population_reports_zero_and_no_percentiles_on_both_paths() -> None:
    """A window that measured nothing reads the same off-loop and on it: `0`, and `None` percentiles.

    The keys must still be present — the digest prints its lines whatever the window holds, so a key
    that disappeared on one path only would read as a broken page rather than as a quiet fleet.
    """
    build = {"column": RequestLog.warm_gate_ms, "conds": _conds(),
             "extra": [RequestLog.warm_gate_ms > 1_000_000]}
    on_loop, on_thread = _both_ways(build)
    assert on_loop == on_thread
    assert on_loop["rows"] == 0
    assert on_loop["avg_ms"] is None and on_loop["max_ms"] is None
    assert on_loop["p50_ms"] is None and on_loop["p90_ms"] is None and on_loop["p99_ms"] is None


async def _digest(session) -> dict:
    return await analytics.routing_digest(session, since=_SINCE, user_id=None)


def test_the_whole_digest_is_the_same_dict_whichever_executor_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every figure the page prints, not only the reads the thread move touched.

    `routing_digest` asks for a reader itself, so the session path is reached by taking the reader away.
    Comparing the entire result catches what this file's other tests cannot: a population the digest
    narrows differently, a quantile taken over the wrong `extra`, a section that reads the ledger through
    one path and shapes it two ways.
    """
    async def _go() -> tuple[dict, dict]:
        factory = get_session_factory()
        async with factory() as session:
            with_reader = await _digest(session)
        monkeypatch.setattr(analytics, "ledger_reader", lambda: None)
        async with factory() as session:
            without = await _digest(session)
        return with_reader, without

    with_reader, without = asyncio.run(_go())
    differ = sorted(key for key in without if with_reader.get(key) != without[key])
    assert differ == [], f"the digest changed shape when its reads left the loop: {differ}"
    # The sections the ruling moved are non-trivial here, or the equality above would be vacuous.
    assert with_reader["queue_wait"]["served"]["rows"] == 7
    assert with_reader["queue_wait"]["served"]["p50_ms"] == 50
    assert with_reader["load_windows"]["loads"]["p50_ms"] == 1_200
    assert with_reader["verdicts"]["lease"]["rotation_age"]["rows"] == 2


@pytest.mark.parametrize("sql", [
    "UPDATE requestlog SET queue_wait_ms = queue_wait_ms + 1",
    "DELETE FROM requestlog WHERE model_requested = 'offloop-nothing'",
])
def test_the_read_connection_cannot_write(sql: str) -> None:
    """`mode=ro` is this path's safety: a defect in a digest query cannot damage a ledger.

    The failure is raised rather than swallowed on purpose. An *open* that fails is an environment
    condition and falls back to the session; a statement that fails is a bug, and re-running it on the
    loop would hide it.
    """
    reader = ledger_reader()
    assert reader is not None

    async def _go() -> None:
        with pytest.raises(sqlite3.Error) as excinfo:
            await reader.fetch_all([text(sql)])
        assert "read" in str(excinfo.value).lower()

    asyncio.run(_go())


def test_a_digest_read_runs_on_a_worker_thread() -> None:
    """The property the ruling was asked for: the sort is not on the loop that serves inference.

    Proven by naming the thread the work ran on rather than by timing something, which a loaded machine
    could fail for reasons unrelated to this code.
    """
    reader = ledger_reader()
    assert reader is not None
    loop_thread = threading.current_thread()
    seen: dict[str, threading.Thread] = {}
    original = reader._fetch_sync

    def traced(sqls):
        seen["thread"] = threading.current_thread()
        return original(sqls)

    reader._fetch_sync = traced  # type: ignore[method-assign]

    async def _go() -> None:
        rows = await reader.fetch_all([select(RequestLog.id).where(
            RequestLog.model_requested == MODEL).limit(1)])
        assert rows is not None and len(rows) == 1

    asyncio.run(_go())
    assert "thread" in seen, "the read never went through a thread"
    assert seen["thread"] is not loop_thread
    assert seen["thread"] is not threading.main_thread()


def test_a_database_that_is_not_a_file_has_no_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """An in-memory database, or none on disk yet, keeps using the session — the reader is not offered.

    This is the fallback the digest depends on: a reader here would open *a different database* than the
    one the app holds, and a digest would quietly report somebody else's empty ledger.
    """
    for url in ("sqlite+aiosqlite:///:memory:", "sqlite+aiosqlite:///missing/ledger.db"):
        fake = types.SimpleNamespace(url=make_url(url))
        monkeypatch.setattr(db, "get_engine", lambda engine=fake: engine)
        assert reader_module.database_file() is None
        assert ledger_reader() is None


def test_a_file_that_cannot_be_opened_falls_back_instead_of_failing() -> None:
    """The degradation path is a signal, not an exception: `None` means "read it on the session".

    A WAL snapshot this process cannot recover, or a file removed between the check and the open, must
    not turn an operator's digest into a 500 during the incident they opened it to understand.
    """
    reader = LedgerReader(Path("/tmp/opencode/offloop-not-here.db"))

    async def _go() -> None:
        assert await reader.fetch_all([select(RequestLog.id).limit(1)]) is None

    asyncio.run(_go())
