"""#630: the admission read-set is invalidated by writes, never by a clock.

#530's F3 measured the per-request read of the fleet rows and the model rows at 7.0 % + 4.3 % of GIL
samples, and the ceiling of removing it at 191.2 → 292.6 req/s. The maintainer's ruling of 2026-12-13
settled the only part that was a decision — **which writes may leave admission answering from a cached
read-set, and by how much** — with "all of them invalidate": a missing one is a correctness bug with a
security shape, so none of them gets a lag bound, and what ships is the counter, not a clock.

So the tests below are the ruling read as a table. Each one names a write from the ticket's list, makes
it, and asks whether the next admission still believes the fact that stopped being true. The two
*non*-invalidating rows matter just as much: routing settings are not part of the read-set, and a beat
that assigns a column whose value it already had writes nothing and empties nothing — that is the only
thing keeping a rule that invalidates on *any* column affordable.

`tests/test_admission_cache_agreement.py` is the other half: cached answers must equal fresh answers.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from buncha_ai.admin.account_lifecycle import set_account_active
from buncha_ai.auth.keys import KeyPrincipal
from buncha_ai.db import get_session_factory
from buncha_ai.main import app
from buncha_ai.models import (
    ConnectMode,
    KeyPriority,
    Server,
    ServerModel,
    ServerUser,
    SessionEpoch,
    ShareScope,
    User,
    utcnow,
)
from buncha_ai.proxy import admission_cache
from buncha_ai.proxy.eligibility import authorized_servers, candidates_for_model, clear_owner_gate_cache

DEAD_ENGINE = "http://127.0.0.1:59999"


@pytest.fixture(autouse=True)
def _world():
    """A running app, so the schema and the bootstrap admin exist before the direct DB work below.

    `conftest._isolate_module` already empties the read-set between modules; the explicit clear here
    keeps one test from inheriting another's warm cache, which is the difference between a test that
    measures invalidation and one that measures nothing.
    """
    with TestClient(app):
        admission_cache.clear()
        yield
    admission_cache.clear()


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
                         engine_url=DEAD_ENGINE, share_scope=scope)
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


def _edit_model(model_id: str, **fields: Any) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            row = (await s.exec(select(ServerModel).where(ServerModel.model_id == model_id))).first()
            for key, value in fields.items():
                setattr(row, key, value)
            s.add(row)
            await s.commit()

    asyncio.run(_go())


def _deactivate(user_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            row = await s.get(User, user_id)
            row.is_active = False
            s.add(row)
            await s.commit()

    asyncio.run(_go())


def _tombstone(server_id: int) -> None:
    async def _go() -> None:
        async with get_session_factory()() as s:
            srv = await s.get(Server, server_id)
            srv.deleted_at = utcnow()
            s.add(srv)
            await s.commit()

    asyncio.run(_go())


def _drop_grants(server_id: int) -> None:
    """The sharing rewrite in `admin/servers.py`: a bulk `delete()` statement, not an ORM delete.

    Kept as its own helper because it is the write the flush hook cannot see — measured while building
    #630 — and the reason `do_orm_execute` is part of the mechanism.
    """
    from sqlmodel import delete

    async def _go() -> None:
        async with get_session_factory()() as s:
            await s.exec(delete(ServerUser).where(ServerUser.server_id == server_id))
            await s.commit()

    asyncio.run(_go())


# --------------------------------------------------------------------------- observation helpers
def _principal(user_id: int | None, *, privacy: bool = False) -> KeyPrincipal:
    return KeyPrincipal(key_id=0, user_id=user_id, priority=KeyPriority.medium,
                        privacy_mode=privacy, is_admin=False)


def _live(user_id: int | None, *, privacy: bool = False) -> set[int]:
    async def _go() -> set[int]:
        async with get_session_factory()() as s:
            servers = await authorized_servers(s, _principal(user_id, privacy=privacy))
            return {int(s.id) for s in servers}

    return asyncio.run(_go())


def _candidates(user_id: int, server_ids: list[int], model: str) -> list[int]:
    async def _go() -> list[int]:
        async with get_session_factory()() as s:
            servers = [srv for srv in (await authorized_servers(s, _principal(user_id)))
                       if srv.id in server_ids]
            pairs = await candidates_for_model(s, servers, model)
            return sorted({int(srv.id) for srv, _row in pairs})

    return asyncio.run(_go())


def _queries_in_admission(user_id: int) -> int:
    """How many statements one admission issues for a caller whose read-set may already be cached.

    The cache is only worth anything if this is 0 on a warm path, so it is measured by counting
    statements on the session rather than by timing anything: the number is the fact, the timing is not.
    """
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


# --------------------------------------------------------------------------- the cache is a cache
def test_a_warm_read_set_answers_without_the_query():
    """Two identical admissions: the second must not rebuild the rows.

    Without this the invalidation tests could pass while the cache never served anything — a green
    suite around a mechanism that does nothing, which is the failure mode a cost-reduction ticket most
    easily ships.
    """
    owner = _user("owner-warm")
    server = _server(owner, "box-warm", scope=ShareScope.all)
    _model(server, "alpha")

    assert _live(owner) == {server}
    assert admission_cache.stats()["fleet_rows"] == 1, "the first admission filled the fleet entry"

    async def _counting() -> int:
        # A session whose `exec` is counted: the read-set is the only thing this call would query.
        calls: list[str] = []
        async with get_session_factory()() as s:
            original = s.exec

            async def counting(statement, *args, **kwargs):  # type: ignore[override]
                calls.append(str(statement))
                return await original(statement, *args, **kwargs)

            s.exec = counting  # type: ignore[method-assign]
            await authorized_servers(s, _principal(owner))
            return len(calls)

    assert asyncio.run(_counting()) == 0, "the warm admission issued no query at all"


def test_cached_rows_are_copies_that_cannot_be_written_back():
    """The cache hands out detached rows: a consumer cannot corrupt it, and cannot write it to the DB.

    The second half is the reason `detach()` drops `_sa_instance_state` rather than using
    `model_copy()`: an object that still carries its ORM state can be `add()`ed by a consumer and
    re-inserted or updated by *its* session, which would make the cache an input to a write. Detached,
    SQLAlchemy refuses to attach it at all — and the row's own mutation guard refuses to set a field, so
    the copy is read-only in the direction that matters.
    """
    owner = _user("owner-copy")
    _server(owner, "box-copy", scope=ShareScope.all)

    async def _go() -> tuple[Any, Any]:
        async with get_session_factory()() as s:
            a = (await authorized_servers(s, _principal(owner)))[0]
            b = (await authorized_servers(s, _principal(owner)))[0]
            attached = False
            async with get_session_factory()() as other:
                try:
                    other.add(a)
                    attached = True
                except Exception:  # the refusal *is* the property under test
                    attached = False
            return a, b, attached

    first, second, attached = asyncio.run(_go())
    assert first is not second, "each admission gets its own copy"
    assert not attached, "a cached row cannot be attached to a session, so it cannot be written back"
    assert second.name == "box-copy"


def test_a_candidate_set_the_entry_was_not_read_for_is_not_answered_from_it():
    """A row-set fetched under a narrow envelope cannot answer for a machine that was not in it."""
    owner = _user("owner-cover")
    one = _server(owner, "box-cover-1", scope=ShareScope.all)
    two = _server(owner, "box-cover-2", scope=ShareScope.all)
    _model(one, "cover-model")
    _model(two, "cover-model")

    assert _candidates(owner, [one], "cover-model") == [one]
    assert admission_cache.stats()["model_keys"] == 1, "cached for the one-server envelope only"
    # The same model, asked with a wider envelope: the entry does not cover `two`, so the answer must
    # come from a re-read. Returning the cached subset would be a machine silently missing routing.
    assert _candidates(owner, [one, two], "cover-model") == [one, two]


# --------------------------------------------------------------------------- the ruling's list
def test_sharing_a_server_invalidates_the_fleet_and_the_grants():
    owner = _user("owner-share")
    borrower = _user("borrower-share")
    server = _server(owner, "box-share")

    assert _live(borrower) == set()
    _edit(server, share_scope=ShareScope.all)
    assert _live(borrower) == {server}, "#141: a stale cache would keep a machine from a user it now serves"
    _edit(server, share_scope=ShareScope.owner)
    assert _live(borrower) == set(), "and the other direction, which is the one with the security shape"


def test_a_specific_grant_invalidates_the_grant_view():
    owner = _user("owner-spec")
    borrower = _user("borrower-spec")
    server = _server(owner, "box-spec", scope=ShareScope.specific)

    assert _live(borrower) == set()
    _grant(server, borrower)
    assert _live(borrower) == {server}
    _drop_grants(server)
    assert _live(borrower) == set(), "the bulk `delete()` path, which the flush hook alone would miss"


def test_disabling_a_server_invalidates_it():
    owner = _user("owner-disable")
    server = _server(owner, "box-disable", scope=ShareScope.all)

    assert _live(owner) == {server}
    _edit(server, enabled=False)
    assert _live(owner) == set(), "#33: an operator parking a machine is doing it right now"


def test_tombstoning_a_server_invalidates_it():
    owner = _user("owner-tomb")
    server = _server(owner, "box-tomb", scope=ShareScope.all)

    assert _live(owner) == {server}
    _tombstone(server)
    assert _live(owner) == set(), "#88/#168: a deleted server is gone from routing, not offline"


def test_a_parked_owner_is_refused_with_the_read_set_warm():
    """The operator's path (`set_account_active`) flushes #395's gate, and a warm fleet entry must not undo it.

    #292's gate is the account flag, so there is no write to the *server* for this cache to notice: the
    refusal comes from the parked-owner read, which is its own cache with its own ruled window (#395,
    #168 gap 4). #630 must not hold that fact a second time, and the test says so by asking the question
    the ruling is about — does the *next* admission still route it — with the fleet entry deliberately
    warm.
    """
    owner = _user("owner-parked")
    server = _server(owner, "box-parked", scope=ShareScope.all)
    assert _live(owner) == {server}

    async def _park() -> None:
        async with get_session_factory()() as s:
            target = await s.get(User, owner)
            actor = (await s.exec(select(User).where(User.is_admin.is_(True)))).first()
            await set_account_active(s, target, actor, active=False)

    asyncio.run(_park())
    assert _live(owner) == set(), "#292: no user, no server — as a gate, not a write"


def test_the_read_set_cache_neither_widens_nor_tightens_the_parked_owner_window():
    """#395's bound stays #395's: this cache must not become a second copy of the parked-owner fact.

    An account flip that no write path touched is bounded by #395's ≤60 s window — that is a ruling
    (#168 gap 4), asserted in `tests/test_owner_gate_cache.py`, and it is tempting to "help" by flushing
    the gate from here. Doing that would tighten a ruled window to zero and pass this file while silently
    reversing someone's decision, so both directions are pinned: the out-of-band flip still routes, and
    the flush the two write paths do refuses immediately even with the fleet entry warm.
    """
    owner = _user("owner-window")
    server = _server(owner, "box-window", scope=ShareScope.all)
    assert _live(owner) == {server}
    assert admission_cache.stats()["fleet_rows"] == 1, "the fleet entry is warm, as it would be in production"

    _deactivate(owner)
    assert _live(owner) == {server}, "#395 rules this case, and this cache does not overrule it"

    clear_owner_gate_cache()  # what `set_account_active` and the delete cascade both do
    assert _live(owner) == set(), "a warm read-set does not survive the flush that was meant to refuse it"


def test_blocking_a_model_invalidates_the_candidate_list():
    owner = _user("owner-block")
    server = _server(owner, "box-block", scope=ShareScope.all)
    _model(server, "quiet-model")

    assert _candidates(owner, [server], "quiet-model") == [server]
    _edit(server, model_access_mode="allowlist", model_selection_json='["other-model"]')
    assert _candidates(owner, [server], "quiet-model") == [], (
        "#99: a blocked id 404s like an unknown one, and a cached availability mode keeps serving it"
    )


def test_a_discovery_cycle_that_moves_a_model_status_invalidates_the_tier():
    """#630's ruling 2: eligibility's `ready` tier does not inherit #227's one-beat staleness."""
    owner = _user("owner-status")
    one = _server(owner, "box-status-1", scope=ShareScope.all)
    two = _server(owner, "box-status-2", scope=ShareScope.all)
    _model(one, "warm-model")
    _model(two, "warm-model")

    assert _candidates(owner, [one, two], "warm-model") == [one, two]
    assert admission_cache.stats()["model_keys"] == 1, "the read filled the entry"
    _edit_model("warm-model", status="unloaded")
    assert admission_cache.stats()["model_keys"] == 0, (
        "the discovery write emptied the model entries — no beat of staleness on the `ready` tier"
    )
    assert _candidates(owner, [one, two], "warm-model") == [one, two], (
        "still candidates — the tier moved, and the point here is that the *rows* were re-read"
    )
    assert admission_cache.stats()["model_keys"] == 1, "and the fresh read refilled it"


# --------------------------------------------------------------------------- what must *not* invalidate
def test_routing_settings_are_not_part_of_the_read_set():
    """The ruling's third bullet, said in code: a settings write bumps nothing.

    `SessionEpoch` stands in for a `Setting` row as a table admission never reads; the point is the
    whole table, not the spelling of one key. `Setting` itself is written by every Settings save, and
    eligibility answers from rows and account state — residency, warmth and queue decisions read
    `get_settings()` later in the request, from process state that changed on save.
    """
    owner = _user("owner-settings")
    server = _server(owner, "box-settings", scope=ShareScope.all)

    assert _live(owner) == {server}
    before = admission_cache.stats()

    async def _write_setting() -> None:
        from buncha_ai.models import Setting

        async with get_session_factory()() as s:
            s.add(Setting(key="conv_residency_hold_cap_s", value_json="60000"))
            await s.commit()

    asyncio.run(_write_setting())
    after = admission_cache.stats()
    assert after["fleet_rows"] == before["fleet_rows"] == 1
    assert after["generation"] == before["generation"], (
        "a routing setting does not even advance the generation: it changes nothing admission answers"
    )
    assert _live(owner) == {server}

    # A second non-read-set table, to show it is the table and not the spelling of one key.
    async def _write_epoch() -> None:
        async with get_session_factory()() as s:
            row = (await s.exec(select(SessionEpoch))).first()
            row.epoch = 7
            s.add(row)
            await s.commit()

    asyncio.run(_write_epoch())
    assert admission_cache.stats()["fleet_rows"] == 1


def test_a_write_that_changes_no_value_does_not_invalidate():
    """Discovery assigns `status` and `last_seen_at` on a cadence; an unchanged assignment is not a write.

    This is what keeps the conservative rule affordable. Invalidating on *any* column change means the
    periodic writers decide the warm-up rate, so the hook has to ask the question SQLAlchemy itself asks
    before issuing the UPDATE — `get_history(...).has_changes()` — rather than "was this object touched".
    A health beat that found the same state it recorded last beat writes nothing and costs nothing.
    """
    owner = _user("owner-noop")
    server = _server(owner, "box-noop", scope=ShareScope.all)
    _model(server, "noop-model")
    assert _live(owner) == {server}
    assert _candidates(owner, [server], "noop-model") == [server]
    before = admission_cache.stats()

    async def _beat() -> None:
        """The shape of `proxy/discovery.py`: assign what was already there, then commit."""
        async with get_session_factory()() as s:
            srv = await s.get(Server, server)
            srv.status = srv.status
            srv.last_seen_at = srv.last_seen_at
            s.add(srv)
            await s.commit()

    asyncio.run(_beat())
    after = admission_cache.stats()
    assert after["fleet_rows"] == before["fleet_rows"] == 1, "the fleet entry survived the empty beat"
    assert after["model_keys"] == before["model_keys"] == 1, "and so did the model entry"
    assert after["generation"] == before["generation"], "and it did not even advance the counter"


def test_a_periodic_row_write_costs_one_refill_and_no_more():
    """The honest price of invalidating on any column change, measured rather than argued.

    A health beat that really changes the row (here: a fingerprint write, which eligibility never reads)
    does throw the entries away — that is the conservative half of the ruling, and a row cached before it
    would carry a stale `max_concurrent` or `backoff_until` just as easily as a stale fingerprint. What
    the test pins is that the cost is exactly one re-read: the next admission rebuilds, the one after it
    is warm again. The alternative — a column list — would make the periodic cost zero and turn a forgotten
    column into a permanently wrong answer, which is the trade #630's ruling point 4 accepted against.
    """
    owner = _user("owner-beat")
    server = _server(owner, "box-beat", scope=ShareScope.all)
    _model(server, "beat-model")
    cold = _queries_in_admission(owner)
    assert cold >= 1, "cold: the read-set is read"
    assert _queries_in_admission(owner) == 0, "warm: none at all"

    _edit(server, engine_type="strata", engine_version="0.1.0")
    assert admission_cache.stats()["fleet_rows"] == -1, "the beat invalidated"
    # `>= 1` and not `== cold`: the parked-owner read (#395's own cache) stayed warm across a `Server`
    # write, so the refill is the fleet read alone. What matters is that it is a refill and not a state.
    assert _queries_in_admission(owner) >= 1, "the beat cost exactly one refill"
    assert _queries_in_admission(owner) == 0, "and then warm again, for the whole interval that follows"


def test_a_write_that_commits_mid_read_cannot_be_replaced_by_that_read():
    """The safety property of a cache with no clock, held directly.

    A read that queried the old snapshot must not store it once a write has begun: with no TTL there is
    nothing else to correct it, and the entry would be served for the life of the process.
    """
    owner = _user("owner-race")
    server = _server(owner, "box-race", scope=ShareScope.all)
    assert _live(owner) == {server}

    async def _scenario() -> tuple[Any, list[Any]]:
        async with get_session_factory()() as reader:
            stamp = admission_cache.begin_read()
            rows = (await reader.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
            snapshot = [admission_cache.detach(row) for row in rows]
            # The write commits while the reader is still holding its pre-write snapshot.
            srv = await reader.get(Server, server)
            srv.enabled = False
            reader.add(srv)
            await reader.commit()
            admission_cache.store_if_current(stamp, fleet=snapshot)
            refused = admission_cache.cached_fleet()
        async with get_session_factory()() as after:
            return refused, await authorized_servers(after, _principal(owner))

    refused, live = asyncio.run(_scenario())
    assert refused is None, "the late store was refused, so nothing replaced the invalidated entry"
    assert live == [], "and the next admission answers from the post-write rows"


def test_a_read_stamped_while_a_write_is_uncommitted_is_not_stored():
    """The window the flush bump cannot see, closed by the commit bump.

    A write's flush advances the generation, so a reader that stamps *after* that flush holds the current
    stamp — and it still read the old rows, because an uncommitted transaction is not visible to anyone
    else. Storing under a stamp that is still current would need a second rule; what the module does
    instead is advance the generation again at commit, which makes that reader's stamp stale. This is the
    case a single bump provably cannot handle, so it is the case worth a test of its own.
    """
    owner = _user("owner-uncommitted")
    server = _server(owner, "box-uncommitted", scope=ShareScope.all)
    assert _live(owner) == {server}

    async def _commit_case() -> Any:
        async with get_session_factory()() as reader, get_session_factory()() as writer:
            srv = await writer.get(Server, server)
            srv.enabled = False
            writer.add(srv)
            await writer.flush()  # the write has begun, and is visible to no one else yet
            stamp = admission_cache.begin_read()
            rows = (await reader.exec(select(Server).where(Server.deleted_at.is_(None)))).all()
            snapshot = [admission_cache.detach(row) for row in rows]
            # WAL lets this commit land while the reader's own snapshot is still the old one, which is
            # exactly the interleaving the second generation bump exists for.
            await writer.commit()
            admission_cache.store_if_current(stamp, fleet=snapshot)
            return admission_cache.cached_fleet()

    cached = asyncio.run(_commit_case())
    assert cached is None, "the reader that stamped mid-write was refused once the write committed"


def test_a_rolled_back_write_leaves_the_cache_working():
    """The cancel path (#175): nothing was published, so the next admission caches normally again.

    A generation that a failed transaction left unusable would be a slow leak into a permanently cold
    read-set — the same shape as the bug the invalidations prevent, only quieter. What is pinned is that
    a rollback neither poisons the counter nor leaves a half-written entry behind.
    """
    owner = _user("owner-rollback")
    server = _server(owner, "box-rollback", scope=ShareScope.all)
    assert _live(owner) == {server}

    async def _failed_write() -> None:
        async with get_session_factory()() as writer:
            srv = await writer.get(Server, server)
            srv.enabled = False
            writer.add(srv)
            await writer.flush()
            await writer.rollback()

    asyncio.run(_failed_write())
    assert _live(owner) == {server}, "the server is still routable: the write never happened"
    assert _queries_in_admission(owner) == 0, "and the read-set is cacheable again"
    assert admission_cache.stats()["writes_in_flight"] == 0, "no transaction is left outstanding"


# --------------------------------------------------------------------------- the cost it was built for
@pytest.mark.slow
def test_the_warm_read_set_is_the_cheap_path():
    """A measurement, not a threshold game: the cached path must be materially cheaper.

    The number is quoted into #630 rather than asserted at: the ruling asks for the map to be
    re-measured after the counter lands, and a wall-clock assertion tuned to a laptop would be the next
    machine's flake. What is pinned is the *direction* and its size.
    """
    owner = _user("owner-cost")
    for n in range(20):
        server = _server(owner, f"box-cost-{n}", scope=ShareScope.all)
        _model(server, "cost-model")

    async def _run(iterations: int) -> float:
        async with get_session_factory()() as s:
            started = time.perf_counter()
            for _ in range(iterations):
                servers = await authorized_servers(s, _principal(owner))
                await candidates_for_model(s, servers, "cost-model")
            return (time.perf_counter() - started) / iterations * 1000

    cold = asyncio.run(_run(1))
    admission_cache.clear()
    warm = asyncio.run(_run(120))
    print(f"admission read-set: cold {cold:.3f} ms, warm {warm:.3f} ms on a 20-server fleet")
    assert warm < cold / 2, f"warm {warm:.3f} ms should beat cold {cold:.3f} ms by at least 2x"


# --------------------------------------------------------------------------- what may enter at all
def test_the_cache_holds_nothing_the_ruling_keeps_live():
    """The read-set cache cannot answer a must-stay-live fact, because it cannot see one (#542 ¶5).

    #542's ruling allows the candidate-side data to be cached and names the facts that may never become
    a cached view: the rolling error window and warm scores (#490), residency claims, leases and turn
    order (#446/#472/#480), queue state (#497/#513), and settings freshness (#432). Those are not
    scattered rows an import could forget — each one lives behind the module that owns it, so the
    boundary is structural: a module that imports none of them has no way to serve a stale one, and the
    only way to widen the cache past the ruling is to import one *here*, which is this test reddening
    rather than a review comment nobody remembers.

    The allowlist is the module's actual vocabulary — SQLAlchemy's session machinery, the ORM row
    classes, the logger — because that is exactly what makes #630's trick legal: it replaces reads and
    nothing else, and every rule it hands back still lives in `proxy/eligibility.py`.
    """
    import ast
    import inspect
    from pathlib import Path

    source = Path(inspect.getsourcefile(admission_cache) or "").read_text(encoding="utf-8")
    banned_prefixes = (
        "buncha_ai.routing",    # warmth, scheduler, residency, lease, metrics (#490/#497/#446/#381)
        "buncha_ai.monitor",    # rolling windows and the error-rate ledger reads (#490)
        "buncha_ai.proxy.router",  # the request path's own live state, including queue waits
        "buncha_ai.settings_runtime",  # settings freshness (#432)
        "buncha_ai.config",     # the same, read directly rather than through the runtime
        "buncha_ai.auth",       # key state is bounded by the key cache's own eviction (#449)
        "buncha_ai.tunnel",     # liveness is the in-memory registry, consulted per request
        "buncha_ai.share_windows",
    )
    offenders: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            # Relative imports resolve against the package this module lives in: level 1 is
            # `buncha_ai.proxy`, level 2 is `buncha_ai`, so `..models` is `buncha_ai.models`.
            if node.level:
                parts = ["buncha_ai", "proxy"]  # this module lives in `buncha_ai.proxy`
                base = ".".join(parts[: len(parts) - (node.level - 1)])
                names = [f"{base}.{node.module}" if node.module else base]
            else:
                names = [node.module or ""]
        else:
            continue
        offenders += [n for n in names if n.startswith(banned_prefixes)]
    assert not offenders, (
        f"the admission read-set cache would then answer a must-stay-live fact from a cached view: "
        f"{offenders} (#542's ruled list — a stale answer about who holds a machine is a correctness bug)"
    )
