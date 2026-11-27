"""#491 — the 1 h error window survives a restart (SPEC-S1's remaining half).

#490 made the three EWMAs come back at boot. This file covers the fourth term, the one it
deliberately left cold: `ServerRuntime.error_rate_1h()`, the ratio over a rolling list of individual
outcomes that `scoring.py` spends `score_w_err` on. A lone ratio cannot rebuild the outcomes behind
it, so the row now carries the two counts it was computed from — `ServerMetrics.ok_1h` and
`bad_1h` — and `load_scores_from_db` re-seeds the window from them.

**Why counts, and why not stamps.** The ratio without a denominator is one number answering two
different questions: 3 failures of 10 requests and 300 of 1000 are both `0.30`, and they are not the
same machine. The stamps are not persistable either — the live window is keyed on
`time.monotonic()`, which is process-relative, so a stamp carried across a restart is a number with
no meaning in the next process. The counts are the whole measurement, and the row's own wall-clock
`ts` is the only evidence the next process has of how much of that window is still within an hour.

Coverage: the ratio and the counts being one measurement seen two ways; `NULL` meaning "nothing was
measured" rather than "zero were measured" (#66); a clean hour being a measurement, stored as a real
zero; the counts round-tripping at the ratio they were written with; an old row restoring only the
part of its window still inside an hour instead of buying the machine a free extra hour; a window
older than the window restoring nothing; the live measurement never being overwritten by a snapshot
of the last process; and the restored figure reaching the ranking that decides where traffic goes.
"""
from __future__ import annotations

import time
import uuid
from datetime import timedelta

import pytest
from sqlmodel import select

from llm_router.db import get_session_factory
from llm_router.models import KeyPriority, ServerMetrics
from llm_router.routing import metrics as metrics_mod
from llm_router.routing.metrics import (
    load_scores_from_db,
    metrics_registry,
    snapshot_to_db,
)
from llm_router.routing.scoring import rank_candidates
from sim_fleet import admin_id, bare_server

ERROR_WINDOW_S = metrics_mod._ERROR_WINDOW_S


def _uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _cold_registry():
    """Every test starts with nothing measured in memory, and retires what it measured.

    `metrics_registry` is process-global and the database is reset per module rather than per test,
    so without this one test's seeded window would be read back by the next test's
    `load_scores_from_db`, and every count assertion would silently describe two machines' traffic.
    """
    built: list[int] = []
    metrics_registry.clear()
    yield built
    for server_id in built:
        metrics_registry.drop(server_id)
    metrics_registry.clear()


async def _make_box(name: str) -> int:
    owner = await admin_id()
    server = await bare_server(owner, name)
    return int(server.id)


async def _newest_row(server_id: int) -> ServerMetrics:
    factory = get_session_factory()
    async with factory() as session:
        rows = (await session.exec(
            select(ServerMetrics)
            .where(ServerMetrics.server_id == server_id)
            .order_by(ServerMetrics.ts.desc())
        )).all()
    assert rows, f"server {server_id}: snapshot_to_db wrote no row"
    return rows[0]


def _record(server_id: int, *, ok: int, bad: int) -> None:
    """Record a run of completions for one box, `bad` of them failures.

    Through `ServerRuntime.update` rather than by hand-building the deque, because that is the path
    the proxy takes for a real completion and the trimming along the way is part of the measurement.
    """
    rt = metrics_registry.get(server_id)
    for _ in range(ok):
        rt.update(ok=True)
    for _ in range(bad):
        rt.update(ok=False)


async def _restart(*, server_ids: list[int], age_s: float = 0.0) -> None:
    """Snapshot, forget, and read back — the deploy a restart test asks about.

    `age_s` ages the row in the table rather than in the clock, which is the only honest way to
    simulate a process that was down for a while: the window's stamps are monotonic and deliberately
    never stored, so the row's wall-clock `ts` is all the next process has to go on.

    The server's own `created_at` is moved back by the same span, because `load_scores_from_db`
    rejects any row older than the server row it describes — a guard against SQLite reusing a freed
    id and a new machine inheriting the old one's score. Aging only the metrics row would make the
    test fail for that reason rather than the one it is about.
    """
    await snapshot_to_db()
    if age_s:
        from llm_router.models import Server

        factory = get_session_factory()
        async with factory() as session:
            rows = (await session.exec(
                select(ServerMetrics).where(ServerMetrics.server_id.in_(server_ids))
            )).all()
            for row in rows:
                row.ts = row.ts - timedelta(seconds=age_s)
                session.add(row)
            owned = (await session.exec(
                select(Server).where(Server.id.in_(server_ids))
            )).all()
            for server in owned:
                server.created_at = server.created_at - timedelta(seconds=age_s)
                session.add(server)
            await session.commit()
    metrics_registry.clear()
    await load_scores_from_db()


# ------------------------------------------------------------------- the two shapes of one number
async def test_the_ratio_and_the_counts_are_one_measurement_seen_two_ways():
    """`window_counts` and `error_rate_1h` cannot disagree, because one is derived from the other.

    The row carries both shapes now, so a version that computed them independently — one trimming the
    window and one not — would put two numbers on one row describing the same hour and let them
    drift. They are the same measurement, and the code says so by construction.
    """
    server_id = await _make_box(f"counts-{_uid()}")
    _record(server_id, ok=17, bad=3)

    rt = metrics_registry.get(server_id)
    ok, bad = rt.window_counts()
    assert (ok, bad) == (17, 3), (ok, bad)
    assert rt.error_rate_1h() == pytest.approx(3 / 20), (ok, bad)


async def test_a_window_that_held_nothing_is_null_in_the_row_rather_than_zero():
    """#66 again: "nothing was measured" and "nothing failed" are different answers.

    `error_rate_1h()` reports `0.0` for an empty window — that is the neutral default `scoring.py`
    has always read, and this change does not touch it. What the *row* must not do is write `0/0`,
    because the read-back cannot tell that apart from a clean hour, and the difference decides
    whether a restored window is evidence or an absence of one.
    """
    server_id = await _make_box(f"empty-{_uid()}")
    metrics_registry.get(server_id)  # the box exists in the registry and has measured nothing
    await snapshot_to_db()

    row = await _newest_row(server_id)
    assert (row.ok_1h, row.bad_1h) == (None, None), (row.ok_1h, row.bad_1h)
    assert row.error_rate_1h == 0.0  # the dashboard's neutral reading, unchanged


async def test_a_clean_hour_is_a_measurement_and_is_stored_as_a_real_zero():
    """The other side of the same distinction: five successes and no failures *was* measured.

    Storing that as `NULL` would make a machine that answered every request look as unknown as one
    nobody has ever asked, which is exactly the flattening the rest of this file is about.
    """
    server_id = await _make_box(f"clean-{_uid()}")
    _record(server_id, ok=5, bad=0)
    await snapshot_to_db()

    row = await _newest_row(server_id)
    assert (row.ok_1h, row.bad_1h) == (5, 0), (row.ok_1h, row.bad_1h)


# ------------------------------------------------------------------- the window across a restart
async def test_the_window_comes_back_at_the_ratio_it_was_written_with():
    """The ruled fact of #491: a box that was failing 15 % is still known to be failing after a deploy.

    The ratio is asserted rather than the deque, because the deque's contents are an implementation
    detail — it is the placement of the restored entries that makes the ratio survive a trim, and the
    ratio is the number `scoring.py` spends `score_w_err` on.
    """
    server_id = await _make_box(f"roundtrip-{_uid()}")
    _record(server_id, ok=17, bad=3)
    before = metrics_registry.get(server_id).error_rate_1h()

    await _restart(server_ids=[server_id])

    rt = metrics_registry.peek(server_id)
    assert rt is not None, "the registry did not rebuild an entry for a box with a stored window"
    assert rt.window_counts() == (17, 3), rt.window_counts()
    assert rt.error_rate_1h() == pytest.approx(before), (rt.window_counts(), before)


async def test_a_failing_box_is_never_restored_as_a_measured_one_by_a_restart():
    """The failure mode this whole change exists to close, stated as what must not happen.

    Before #491 the error term came back as *nothing*, and `scoring.py` reads nothing as `0.0` — so
    the row that said "this box failed 3 of 20" restarted as a box that had never failed anything.
    `0.0` is not a neutral value here, it is the best score the term can give.
    """
    server_id = await _make_box(f"not-flattered-{_uid()}")
    _record(server_id, ok=17, bad=3)

    await _restart(server_ids=[server_id])

    rt = metrics_registry.get(server_id)
    assert rt.error_rate_1h() > 0.0, (
        "SPEC-S1 / #491: the box failed 3 of 20 completions and restarted looking perfect. "
        f"Window after the restart: {rt.window_counts()}."
    )


async def test_an_old_row_restores_only_the_part_of_its_window_still_inside_an_hour():
    """A row 30 minutes old is evidence about the last 90 minutes, and only half of it is current.

    Restoring all of it and letting it age out at `ts + W` would be the flattering version: the hour
    the machine failed would keep counting for an hour and a half from the snapshot instead of half
    an hour. `restore_error_window` places the counts across the span they actually covered and lets
    `_trim` drop the part already outside the live window — so the surviving count, not just the
    ratio, carries the row's age.
    """
    server_id = await _make_box(f"aged-{_uid()}")
    _record(server_id, ok=17, bad=3)

    age_s = 1800.0
    await _restart(server_ids=[server_id], age_s=age_s)

    rt = metrics_registry.get(server_id)
    ok, bad = rt.window_counts()
    surviving = ok + bad
    # Half the span is outside the live window, so about half the outcomes survive. Tolerance rather
    # than an exact figure because the placement is uniform and the trim boundary is real time.
    assert 8 <= surviving <= 12, f"expected ~10 of 20 outcomes, got {ok} ok / {bad} bad"
    assert bad / surviving == pytest.approx(3 / 20, abs=0.15), (ok, bad)

    # No restored outcome may read as fresher than the end of the span the row measured — that is
    # what stops the restored hour from buying the machine a free extra hour of being believed
    # broken. Outcomes sit at the midpoints of equal sub-buckets across the span, so the newest one
    # is at most half a sub-bucket inside the edge: `age_s` is a floor on its age, and the slack
    # above it is `W / 2N`, which shrinks as the window holds more traffic.
    now = time.monotonic()
    step = ERROR_WINDOW_S / 20.0
    ages = sorted(now - stamp for stamp, _ in rt.outcomes)  # oldest survivor first
    assert ages[0] >= age_s, (
        f"the newest restored outcome reads {ages[0]:.0f}s old, but the row's window ended at "
        f"{age_s:.0f}s. A restored hour must not age more slowly than the hour it came from."
    )
    assert ages[0] <= age_s + step / 2.0 + 5.0, (
        f"newest restored outcome is {ages[0]:.1f}s old; the span it stands for ends at "
        f"{age_s:.0f}s, and half a sub-bucket ({step / 2.0:.0f}s) is the only slack placement allows."
    )
    # And the old end of the span is what got trimmed: nothing here may outlive the live window.
    assert ages[-1] <= ERROR_WINDOW_S, (
        f"an outcome {ages[-1]:.0f}s old survived a trim whose cutoff is {ERROR_WINDOW_S:.0f}s"
    )


async def test_a_window_older_than_the_window_restores_nothing():
    """A row from two hours ago says nothing about the last hour, and must not be believed as if it did.

    `_SCORE_MAX_AGE_S` is 24 h for the EWMAs, which are a decayed average and age gently. The error
    window has a hard edge: outside an hour it holds no evidence at all, so a stale-but-in-range row
    still has to come back cold rather than as a vague accusation.
    """
    server_id = await _make_box(f"stale-{_uid()}")
    _record(server_id, ok=17, bad=3)

    await _restart(server_ids=[server_id], age_s=ERROR_WINDOW_S + 600.0)

    rt = metrics_registry.get(server_id)
    assert rt.window_counts() == (0, 0), rt.window_counts()


async def test_the_live_window_is_never_overwritten_by_the_last_process():
    """Whatever this process measured beats whatever the previous one left behind.

    `load_scores_from_db` runs at boot, where the window is empty, so the guard is not load-bearing
    today — but a re-load after a partial warm-up (a future reload path, or a test rig) must not
    replace real outcomes with the previous process's approximation of them.
    """
    server_id = await _make_box(f"live-wins-{_uid()}")
    _record(server_id, ok=17, bad=3)
    await snapshot_to_db()

    # Come back up and measure something different *before* the read-back runs.
    metrics_registry.clear()
    fresh = metrics_registry.get(server_id)
    for _ in range(10):
        fresh.update(ok=True)
    seeded = await load_scores_from_db()

    rt = metrics_registry.get(server_id)
    assert rt.window_counts() == (10, 0), (
        f"the read-back replaced this process's own outcomes: {rt.window_counts()} "
        f"({seeded} servers seeded)"
    )


# ---------------------------------------------------------------------------- the ranking, reached
def _pair(server_id: int):
    """Two boxes identical in every term the score uses except the error window.

    Same status, same model, no latency or throughput measurement (so both normalise to the neutral
    half), same headroom. The only thing that can separate them is `score_w_err · (1 − error_rate)`,
    which is the term #491 is about. `server_id` is deliberately the smaller for the failing box: the
    score's final tie-break is by id, so if the error window is lost, the traffic falls through to
    exactly the box it should be avoiding.
    """
    from llm_router.models import ConnectMode, ModelStatus, Server, ServerModel

    server = Server(
        id=server_id, owner_id=1, name=f"pair-{server_id}", connect_mode=ConnectMode.direct,
        engine_url=f"http://engine.invalid/{server_id}", max_concurrent=1,
    )
    return server, ServerModel(
        server_id=server_id, model_id="m", status=ModelStatus.ready,
    )


async def test_the_ranking_still_avoids_the_failing_box_after_a_restart():
    """The behaviour, not the bookkeeping: the restored window decides where traffic goes.

    A restart that restored the three EWMAs and lost this term (#490's state) left the two boxes
    identical on every measured term, and the tie-break sent the request to the lower server id —
    which is the box that had been failing. This is the same claim
    `tests/test_design_state.py` makes for latency, asked of the error window.
    """
    bad_id = await _make_box(f"rank-bad-{_uid()}")
    good_id = await _make_box(f"rank-good-{_uid()}")
    _record(bad_id, ok=8, bad=12)
    _record(good_id, ok=20, bad=0)

    bad, bad_sm = _pair(bad_id)
    good, good_sm = _pair(good_id)
    assert rank_candidates([(bad, bad_sm), (good, good_sm)], KeyPriority.medium)[0].server.id == good_id

    await _restart(server_ids=[bad_id, good_id])

    ranked = rank_candidates([(bad, bad_sm), (good, good_sm)], KeyPriority.medium)
    assert ranked[0].server.id == good_id, (
        f"SPEC-S1 / #491: after a restart the traffic went to the box whose stored window says "
        f"{metrics_registry.get(bad_id).window_counts()} — ok then failed — rather than the clean "
        f"one. The error term came back cold and its neutral reading is a perfect score."
    )
