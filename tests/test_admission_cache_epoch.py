"""#839: another worker's write bounds how long this one may answer admission from its read-set.

#630 made admission answer from cached rows and invalidate them on the write that changes them — but
only on a write *this process* ran. A second worker kept its fleet, its grants, its blacklist and its
model rows until it ran such a write itself or restarted: no shared state to tell it otherwise, and #630
ruled no clock. #530 §13 had ruled shared state out for the per-process guards, so the bound was a
decision, and the maintainer made it on 2026-12-14: **option B — a single-row `cacheepoch` that a
watched write bumps inside its own transaction, read by every admission before it uses a cached entry.**

So this file tests the four things that wording turns on:

* the bump rides **with** the write, not after it — visible to another transaction at the same instant
  the write is, and gone if the write is rolled back, which is what rules out the post-commit write whose
  crash window makes staleness permanent;
* a write this process did not run is noticed **before** the next cached answer is used, whichever entry
  it invalidated;
* the cost is what the ruling priced it at: one indexed row per admission, flat in worker count;
* and the two consequences of sharing one coarse number — a mismatch drops all four caches and refuses
  the store of a read that queried before the other worker committed, while the worker that wrote adopts
  its own value so that a mismatch keeps meaning *another* worker wrote.

A second OS process is not available to a pytest run, and is not needed: a `Connection` doing raw SQL
bypasses the ORM hooks exactly as another process's transaction does — this process sees neither the row
change nor any flush of its own — which is the property under test. Where a test needs the *other*
worker to have advanced the generation without changing a routable fact, it says so.

`tests/test_admission_cache_invalidation.py` is the in-process half, and stays the place that rules on
which writes invalidate. The two files are separate because they bound different things: one process's
cache is bounded by hooks, N processes' caches by this row.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.pool import NullPool
from sqlmodel import select

from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.config import get_settings
from buncha_ai.db import get_engine, get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    CacheEpoch,
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ServerUser,
    ShareScope,
    User,
)
from buncha_ai.proxy import admission_cache
from buncha_ai.proxy.eligibility import authorized_servers


@pytest.fixture(autouse=True)
def _world():
    """A running app, so the schema, the bootstrap admin and the seeded singleton row all exist.

    Startup creates the `cacheepoch` row (#839) exactly as it creates #247's, so a test that needs the
    degraded reading deletes the row itself and lets the next test's startup put it back.
    """
    with TestClient(app):
        admission_cache.clear()
        yield
    admission_cache.clear()


# --------------------------------------------------------------------------- the shared row, from outside
def _sync_url() -> str:
    """The live test database as a sync URL, for the connection that stands in for another worker."""
    return get_settings().database_url.replace("+aiosqlite", "")


def _worker_engine() -> sa.engine.Engine:
    """A connection of its own, the way a second worker would hold one.

    `timeout` is SQLite's busy timeout: this process's own health beat may be holding the single writer
    slot for a moment, and a test that failed on `database is locked` would be measuring the suite's
    timing rather than the mechanism under test.
    """
    return sa.create_engine(_sync_url(), poolclass=NullPool, connect_args={"timeout": 5.0})


def _read_epoch(engine: sa.engine.Engine) -> int | None:
    with engine.connect() as conn:
        row = conn.execute(sa.text("SELECT epoch FROM cacheepoch WHERE id = 1")).first()
        return None if row is None else int(row[0])


def _epoch_value() -> int:
    """What a second worker would read, on its own connection."""
    engine = _worker_engine()
    try:
        value = _read_epoch(engine)
        assert value is not None, "startup seeds this row; a test that loses it must say so"
        return value
    finally:
        engine.dispose()


def _epoch_row_present() -> bool:
    engine = _worker_engine()
    try:
        return _read_epoch(engine) is not None
    finally:
        engine.dispose()


def _other_worker_write(*statements: tuple[str, dict[str, Any]]) -> int:
    """One transaction, issued by a writer this process cannot see.

    Raw SQL on its own connection: no session, so no `after_flush` and no `do_orm_execute`, and nothing
    here learns that anything happened — which is exactly the situation #839 bounds. The statements
    commit together, the way a worker's ORM flush and its epoch bump do. Returns the epoch as that
    transaction reads it immediately after its own commit.
    """
    def _go() -> int:
        engine = _worker_engine()
        try:
            with engine.begin() as conn:
                for sql, params in statements:
                    conn.execute(sa.text(sql), params)
                return int(conn.execute(
                    sa.text("SELECT epoch FROM cacheepoch WHERE id = 1")).scalar())
        finally:
            engine.dispose()

    return _go()


def _bump_by_other_worker() -> int:
    """Another worker wrote something watched, and this one has only the epoch to tell it."""
    return _other_worker_write(
        ("UPDATE cacheepoch SET epoch = epoch + 1, updated_at = CURRENT_TIMESTAMP WHERE id = 1", {}),
    )


# --------------------------------------------------------------------------- seeding helpers
def _user(username: str) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            row = User(username=username, password_hash="x", is_admin=False, is_active=True)
            s.add(row)
            await s.commit()
            await s.refresh(row)
            return int(row.id)

    return asyncio.run(_go())


def _server(owner_id: int, name: str, *, scope: ShareScope = ShareScope.owner) -> int:
    async def _go() -> int:
        async with get_session_factory()() as s:
            srv = Server(owner_id=owner_id, name=name, connect_mode=ConnectMode.direct,
                         engine_url="http://127.0.0.1:59999", share_scope=scope)
            s.add(srv)
            await s.commit()
            await s.refresh(srv)
            return int(srv.id)

    return asyncio.run(_go())


def _model(server_id: int, model_id: str) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerModel(server_id=server_id, model_id=model_id))
            await s.commit()

    asyncio.run(_go())


def _grant(server_id: int, user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            s.add(ServerUser(server_id=server_id, user_id=user_id))
            await s.commit()

    asyncio.run(_go())


def _edit(server_id: int, **fields: Any) -> None:
    """Set columns the way an admin route would: load, assign, commit."""
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            for key, value in fields.items():
                setattr(srv, key, value)
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- observation helpers
def _principal(user_id: int) -> KeyPrincipal:
    return KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                        privacy_mode=False, is_admin=False)


def _live(user_id: int) -> set[int]:
    """One admission: which machines this caller may use, and by extension which rows it read."""
    async def _go() -> set[int]:
        async with get_session_factory()() as s:
            return {int(row.id) for row in await authorized_servers(s, _principal(user_id))}

    return asyncio.run(_go())


def _statements_like(user_id: int, needle: str) -> int:
    """How many statements one warm admission issues that mention `needle`.

    Counted at the cursor rather than at `session.exec`, because the #839 read is a `session.get`, which
    `exec` never sees — and the number the ruling prices is statements that reach SQLite.
    """
    seen: list[str] = []

    def _listen(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if needle in statement:
            seen.append(statement)

    sync_engine = get_engine().sync_engine
    event.listen(sync_engine, "before_cursor_execute", _listen)
    try:
        _live(user_id)
    finally:
        event.remove(sync_engine, "before_cursor_execute", _listen)
    return len(seen)


def _exec_count(user_id: int) -> int:
    """Statements one warm admission issues through `session.exec` — the read-set's own queries."""
    async def _go() -> int:
        calls: list[str] = []
        async with get_session_factory()() as s:
            original = s.exec

            async def counting(statement, *args, **kwargs):  # type: ignore[override]
                calls.append(str(statement))
                return await original(statement, *args, **kwargs)

            s.exec = counting  # type: ignore[method-assign]
            await authorized_servers(s, _principal(user_id))
            return len(calls)

    return asyncio.run(_go())


# --------------------------------------------------------------------------- the bump rides with the write
def test_a_watched_write_bumps_the_shared_row_once_per_transaction():
    """The write #630 invalidates locally is the write that tells the other workers.

    Once per transaction, not once per flush: the reader compares values, so a transaction that flushes
    twice has to move the number off what another worker remembers exactly once, and a bump per statement
    would make this row the hottest thing in an admin write for no gain.
    """
    owner = _user("epoch-owner")
    server = _server(owner, "epoch-box", scope=ShareScope.all)
    before = _epoch_value()

    _edit(server, enabled=False)
    assert _epoch_value() == before + 1

    _edit(server, enabled=True)
    assert _epoch_value() == before + 2


def test_a_write_that_changes_nothing_leaves_the_shared_row_alone():
    """#630's other half, read on the shared side: discovery assigns values it already had.

    The health beat and the discovery cycle assign every interval; an assignment whose value is unchanged
    issues no UPDATE here and must not bump there either, or the bound the ruling priced as "one refill
    per beat" becomes a cache miss per beat per worker.
    """
    owner = _user("epoch-noop")
    server = _server(owner, "epoch-noop-box", scope=ShareScope.all)
    before = _epoch_value()

    _edit(server, enabled=True)  # the value it already had
    assert _epoch_value() == before, "a write that changes nothing is not an invalidation anywhere"


def test_the_worker_that_wrote_does_not_pay_a_second_invalidation():
    """A write here bumps the row and adopts the value, so the next admission matches anyway.

    Without the adoption this process would mismatch on its own write and refill all four caches, which
    is correct but silently widens #630's narrow invalidation: a `userblacklist` write clears the opt-outs
    and nothing else, and would go on clearing the fleet, the grants and the model rows too. So the belief
    moves with the commit that publishes the bump, and a mismatch keeps its meaning: another worker.
    """
    owner = _user("epoch-own")
    server = _server(owner, "epoch-own-box", scope=ShareScope.all)
    assert len(_live(owner)) == 1

    _edit(server, display_name="written here")
    assert admission_cache.stats()["shared_epoch"] == _epoch_value(), "this worker knows its own write"
    assert admission_cache.stats()["epoch_reads"] >= 1
    before = admission_cache.stats()["generation"]
    assert len(_live(owner)) == 1
    assert admission_cache.stats()["generation"] == before, "and the next admission does not drop again"


def test_a_flush_that_is_not_committed_is_not_visible_in_the_shared_row():
    """The bump becomes visible when the write does — the property a post-commit write cannot give.

    Read from a *different* session, because read-your-writes inside the writing transaction would prove
    nothing: what another worker sees is the committed state, WAL and all. Flushing publishes the server
    row and the epoch to nothing but this transaction; committing publishes both together. So a worker
    that reads the new epoch cannot be reading a fleet that lacks the write it announces, and one that
    reads the old one cannot be missing it. That is the whole reason the bump is one UPDATE on the
    writing session's own connection rather than a second write issued after the commit — whose crash
    window would leave the write published and the epoch not, which is permanent staleness.
    """
    owner = _user("epoch-order")
    server = _server(owner, "epoch-order-box", scope=ShareScope.all)
    before = _epoch_value()

    async def _go() -> tuple[int, bool, int, bool]:
        async with get_session_factory()() as writer:
            srv = await writer.get(Server, server)
            srv.enabled = False
            writer.add(srv)
            await writer.flush()
            async with get_session_factory()() as other:
                unseen_epoch = (await other.get(CacheEpoch, 1)).epoch
                unseen_enabled = (await other.get(Server, server)).enabled
            await writer.commit()
            async with get_session_factory()() as after:
                seen_epoch = (await after.get(CacheEpoch, 1)).epoch
                seen_enabled = (await after.get(Server, server)).enabled
            return unseen_epoch, unseen_enabled, seen_epoch, seen_enabled

    unseen_epoch, unseen_enabled, seen_epoch, seen_enabled = asyncio.run(_go())
    assert unseen_epoch == before and unseen_enabled is True, "uncommitted is invisible, to both halves"
    assert seen_epoch == before + 1 and seen_enabled is False, "committed publishes both halves together"


def test_a_rolled_back_write_takes_its_bump_with_it():
    """A write that never happened must not invalidate anything, anywhere.

    #175's cancel path rolls back real transactions. A bump surviving one of those is only a wasted
    re-read; a bump that landed *without* its write is the reverse bug — a generation that says a fact
    changed when it did not, and no future write able to say when it does. Sharing the transaction makes
    both readings impossible, which is why there is no rollback hook for this.
    """
    owner = _user("epoch-rollback")
    server = _server(owner, "epoch-rollback-box", scope=ShareScope.all)
    before = _epoch_value()

    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server)
            srv.enabled = False
            s.add(srv)
            await s.flush()
            await s.rollback()

    asyncio.run(_go())
    assert _epoch_value() == before
    assert _live(owner) == {server}, "and the write itself is gone too, which is the point of one transaction"


def test_the_bulk_statement_path_bumps_the_shared_row_too():
    """The write the flush hook cannot see still tells the other workers.

    `do_orm_execute` exists because a bulk `delete()` produces no `session.deleted` row (#630 measured
    it); the shared bump hangs off the same notice, so a sharing rewrite in one worker invalidates the
    read-sets in the others rather than only the one that ran it.
    """
    owner = _user("epoch-bulk")
    borrower = _user("epoch-bulk-borrower")
    server = _server(owner, "epoch-bulk-box", scope=ShareScope.specific)
    _grant(server, borrower)
    assert _live(borrower) == {server}
    before = _epoch_value()

    async def _drop() -> None:
        from sqlmodel import delete

        async with get_session_factory()() as s:
            await s.exec(delete(ServerUser).where(ServerUser.server_id == server))
            await s.commit()

    asyncio.run(_drop())
    assert _epoch_value() == before + 1
    assert _live(borrower) == set()


# --------------------------------------------------------------------------- the read that bounds it
def test_another_workers_write_is_noticed_by_the_next_admission():
    """The headline: a write this process never saw still changes the next answer.

    The middle assertion is the #630 gap, left standing on purpose — after the raw write the entry here
    is still warm, because nothing local happened. What closes it is the read at the top of
    `_fleet_rows`, which runs before anything may be answered from that entry.
    """
    owner = _user("epoch-crossworker")
    server = _server(owner, "epoch-crossworker-box", scope=ShareScope.all)
    assert _live(owner) == {server}
    assert admission_cache.stats()["fleet_rows"] == 1

    new_epoch = _other_worker_write(
        ("UPDATE server SET enabled = 0 WHERE id = :id", {"id": server}),
        ("UPDATE cacheepoch SET epoch = epoch + 1, updated_at = CURRENT_TIMESTAMP WHERE id = 1", {}),
    )
    assert admission_cache.stats()["fleet_rows"] == 1, "nothing here noticed, which was the whole bug"
    assert admission_cache.stats()["shared_epoch"] != new_epoch

    assert _live(owner) == set(), "#33 read across workers: a parked machine stops getting work"
    assert admission_cache.stats()["shared_epoch"] == new_epoch, "the read noticed, and refilled"


def test_the_epoch_check_drops_every_entry_and_not_only_the_fleet():
    """One row, four caches: the mismatch cannot say which table another worker touched.

    The generation is deliberately coarse. Narrowing it per table would need either four reads per
    admission or a second column nobody ruled, and the conservative direction costs a query while the
    narrow one costs a machine that is disabled, a model that is blocked, or a grant that is gone.

    The entries are filled through the cache's own `store_if_current` rather than by an admission, and
    the rows handed to it are real ones detached the way the request path detaches them. The reason is
    the beat: it writes watched rows in the app's own loop, so a test whose premise is *all four were
    warm when the mismatch arrived* cannot put that premise in the beat's hands. Which entries an
    admission fills, and what invalidates them, is `tests/test_admission_cache_invalidation.py`'s.
    """
    owner = _user("epoch-all")
    server = _server(owner, "epoch-all-box", scope=ShareScope.all)
    _model(server, "epoch-all-model")

    async def _go() -> tuple[dict[str, Any], dict[str, Any]]:
        async with get_session_factory()() as s:
            await admission_cache.verify_shared_epoch(s)
            fleet = [admission_cache.detach(r) for r in (await s.exec(select(Server))).all()]
            models = [admission_cache.detach(r) for r in (await s.exec(select(ServerModel))).all()]
        # Nothing awaitable between the stamp and the store: a store refused by a generation this test
        # moved itself would report the cache as empty rather than as warm.
        admission_cache.store_if_current(
            admission_cache.begin_read(),
            fleet=fleet,
            grants={owner: frozenset()},
            blacklists={owner: (frozenset(), frozenset())},
            models=("epoch-all-model", models, frozenset({server})),
        )
        warm = admission_cache.stats()
        _bump_by_other_worker()
        async with get_session_factory()() as s:
            await admission_cache.verify_shared_epoch(s)
            return warm, admission_cache.stats()

    warm, cold = asyncio.run(_go())
    # `>= 1` rather than exact numbers: this module's tests share one database, so the fleet entry holds
    # every machine the tests before this one seeded. What matters is that each of the four has something.
    assert min(warm["fleet_rows"], warm["grant_accounts"], warm["blacklist_accounts"],
               warm["model_keys"]) >= 1, f"the premise: all four warm, {warm}"
    assert cold["fleet_rows"] == -1, "the fleet entry is gone"
    assert cold["grant_accounts"] == 0, "and the grants with it"
    assert cold["blacklist_accounts"] == 0, "and the opt-outs"
    assert cold["model_keys"] == 0, "and the model rows"
    assert cold["shared_epoch"] is not None and cold["shared_epoch"] != warm["shared_epoch"], \
        "and the belief the entries were filled under is now the row's value"


def test_a_read_in_flight_when_another_worker_wrote_is_not_stored():
    """The rows a read fetched before another worker's commit must not become the cached answer.

    This is why the mismatch bumps the in-process generation rather than only emptying the four
    structures: a request that queried before the other worker committed and stores after it would
    re-install exactly the rows that commit made false, and with no clock nothing ages them out. #630
    already refuses such a store for a write in *this* process; the epoch is what makes another worker's
    write the same event, and a refused store costs one more query.
    """
    owner = _user("epoch-in-flight")
    server = _server(owner, "epoch-in-flight-box", scope=ShareScope.all)
    assert _live(owner) == {server}, "warm, so the generation this read stamps is a filled one"

    async def _go() -> None:
        async with get_session_factory()() as s:
            stamp = admission_cache.begin_read()
            rows = [admission_cache.detach(r) for r in (await s.exec(select(Server))).all()]
        # The other worker commits between this read's query and its store — the interleaving the
        # ruling's "reads it before using a cached entry" is only worth having if this half holds.
        _bump_by_other_worker()
        async with get_session_factory()() as s:
            await admission_cache.verify_shared_epoch(s)
        admission_cache.store_if_current(stamp, fleet=rows)

    asyncio.run(_go())
    assert admission_cache.stats()["fleet_rows"] == -1, "the pre-write rows were refused"
    assert len(_live(owner)) == 1, "and the entry the refusal left behind is filled from the row again"


def test_an_admission_reads_the_shared_row_once():
    """The cost is what the ruling priced: one indexed row per admission, whatever the cache answers.

    A warm admission otherwise issues no statement at all — that is #630's point, pinned in
    `test_a_warm_read_set_answers_without_the_query`. This pins what #839 adds to it, so a change that
    verifies at every consult site (four reads per admission) or re-verifies on a retry shows up as a
    number in a failing test rather than a slowdown nobody measured.
    """
    owner = _user("epoch-cost")
    server = _server(owner, "epoch-cost-box", scope=ShareScope.all)
    assert _live(owner) == {server}

    assert _statements_like(owner, "cacheepoch") == 1, "the one read, and no second one"
    assert _exec_count(owner) == 0, "and the read-set is still what answers"


def test_a_missing_epoch_row_makes_every_admission_reread():
    """Degraded, not stale: if the row is not there, the answer is that anything might be wrong.

    Reading an absent row as epoch 0 would make every worker agree on a number no write ever advanced —
    silent staleness wearing a green test. The safe reading costs a cache miss for the life of the
    instance (until the next boot recreates the row), which is the price that makes the safe choice
    survivable in review, and this is the test that keeps it paid.
    """
    owner = _user("epoch-missing")
    _server(owner, "epoch-missing-box", scope=ShareScope.all)
    assert len(_live(owner)) == 1, "the owner sees their own machine"
    assert admission_cache.stats()["fleet_rows"] == 1
    assert _exec_count(owner) == 0, "warm, with the row present"

    engine = _worker_engine()
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM cacheepoch WHERE id = 1"))
    finally:
        engine.dispose()
    assert not _epoch_row_present()

    assert _exec_count(owner) >= 1, "the read-set is not trusted while the row is gone"
    assert _exec_count(owner) >= 1, "and not again on the admission after that"
    assert admission_cache.stats()["epoch_row_missing"] is True
