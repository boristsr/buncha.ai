"""#1176 stage 2: another worker's settings write reaches this worker's settings object.

#985 §1 said the bound: *"A saved setting or credential takes effect only in the worker that handled the
write; others keep stale values until restart."* The four write doors in `settings_runtime` move this
process's cached `Settings` instance and no other process has any way to learn about it — including
#529's revision counter, which retires an outbound client built from an old timeout. #1176's answer is
#839's mechanism moved onto `Setting` rows: a write bumps `settingsepoch` inside its own transaction,
and each worker compares that row with what it last applied, on its own tick.

So this file holds the five things that wording turns on:

* the bump rides **with** the write — visible to another connection at the same instant the write is, and
  gone if the write rolls back, which is what rules out a post-commit bump whose crash window makes the
  staleness permanent;
* a write that changes nothing bumps nothing, so a Settings-page save that restates 125 unchanged values
  does not make N workers reload (#372's rule, asked with #630's `get_history` question);
* a write this process did not run is applied on the next tick — including the keys the other worker
  *deleted*, which is the half `load_runtime_settings()` cannot answer because at boot an absent field
  still holds the environment's value;
* the writer adopts its own bump, so a mismatch always means another worker wrote;
* and a construction-time timeout moved by another worker bumps #529's revision here, which is what
  retires the outbound client this process built from the old value.

A second OS process is not available to a pytest run, and is not needed, for the reason
`tests/test_admission_cache_epoch.py` states: raw SQL on its own connection bypasses this process's ORM
hooks exactly as another process's transaction does. A test that stands in for another worker issues the
row change **and** the epoch bump in one transaction, because that is what that worker's own hook does.

The app's lifespan starts this worker's tick at 2 s. Every test here asserts either with the lifespan
closed or through a direct `reload_if_settings_moved()` call, so nothing depends on a background beat
landing mid-assertion; the two tests that do exercise the running loop start their own task with a
compressed interval, the way `tests/test_coordination.py` compresses a lease renewal.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.pool import NullPool
from sqlmodel import select

from buncha_ai.auth.tokens import generate_admin_token, hash_token
from buncha_ai.config import Settings, get_settings, runtime_revision
from buncha_ai.db import get_session_factory
from buncha_ai.logging_config import apply_log_level
from buncha_ai.main import app
from buncha_ai.models import AdminApiToken, Setting, User, utcnow
from buncha_ai.settings_epoch import (
    SETTINGS_RELOAD_INTERVAL_S,
    applied_epoch,
    reload_if_settings_moved,
    settings_reload_loop,
    stats,
)
from buncha_ai.settings_epoch import (
    clear as clear_settings_epoch,
)
from buncha_ai.settings_runtime import (
    apply_runtime_settings,
    clear_runtime_setting,
    reset_runtime_settings,
    set_runtime_setting,
)


@pytest.fixture(autouse=True)
def _booted_world():
    """A clean settings document, a booted app, then no running app.

    Two things this buys, both needed by the assertions below:

    * **A clean slate per test.** #985's fresh world is module-scoped, and this file's tests write settings
      rows on purpose, so without clearing them a reload would report keys a previous test left behind and
      an equality assertion on what moved would depend on test order. `reset_runtime_settings()` is the
      repo's own door for that, and the boot below then re-adopts the stamp.
    * **Seeding from the real lifespan** (`ensure_settings_epoch_row`, `main.py`), because "startup puts the
      row there" is one of the things under test. Assertions run with the lifespan closed, so this worker's
      own 2 s tick cannot fire mid-assertion.
    """
    asyncio.run(reset_runtime_settings())
    clear_settings_epoch()
    with TestClient(app):
        yield


def _sync_url() -> str:
    """The live test database as a sync URL, for the connection that stands in for another worker."""
    return get_settings().database_url.replace("+aiosqlite", "")


def _worker_engine() -> sa.engine.Engine:
    """A connection of its own, the way a second worker would hold one.

    `timeout` is SQLite's busy timeout: this process's own health beat may hold the single writer slot for
    a moment, and a test that failed on `database is locked` would be measuring the suite's timing rather
    than the mechanism under test.
    """
    return sa.create_engine(_sync_url(), poolclass=NullPool, connect_args={"timeout": 5.0})


def _row_epoch() -> int | None:
    """What another worker would read from the shared row, on its own connection."""
    engine = _worker_engine()
    try:
        with engine.connect() as conn:
            row = conn.execute(sa.text("SELECT epoch FROM settingsepoch WHERE id = 1")).first()
            return None if row is None else int(row[0])
    finally:
        engine.dispose()


def _other_worker_writes(*statements: tuple[str, dict[str, Any]]) -> int:
    """One transaction by a writer this process cannot see, bumping the stamp as its hook would.

    Raw SQL, so no session and no `after_flush` here: nothing in this process learns that anything
    happened except through the stamp. The statements commit together, which is the property #839 bought
    and #1176 inherits — the settings row and its bump become visible at the same instant.
    """
    engine = _worker_engine()
    try:
        with engine.begin() as conn:
            for sql, params in statements:
                conn.execute(sa.text(sql), params)
            conn.execute(
                sa.text("UPDATE settingsepoch SET epoch = epoch + 1, "
                        "updated_at = CURRENT_TIMESTAMP WHERE id = 1"),
                {},
            )
            return int(conn.execute(
                sa.text("SELECT epoch FROM settingsepoch WHERE id = 1")).scalar())
    finally:
        engine.dispose()


def _set_row_elsewhere(key: str, value: Any) -> int:
    """Another worker saved one setting. Returns the stamp as its transaction read it."""
    return _other_worker_writes(
        ("INSERT OR REPLACE INTO setting (key, value_json) VALUES (:key, :value)",
         {"key": key, "value": json.dumps(value)}),
    )


def _delete_all_rows_elsewhere() -> int:
    """Another worker ran Reset-all: every override gone, one bump."""
    return _other_worker_writes(("DELETE FROM setting", {}))


# --------------------------------------------------------------------------- the stamp, from outside
def test_startup_seeds_the_row_and_this_worker_adopts_it():
    """A boot loads the rows and adopts the stamp, so its first tick has nothing to reload (#1176)."""
    assert _row_epoch() is not None, "startup or its migration must create the singleton row"
    with TestClient(app) as client:
        assert applied_epoch() == _row_epoch()
        # What the tick calls: a freshly booted worker finds nothing to reload, even though it has run no
        # write door since boot. Without the adoption every worker would pay one full reload, and #277's
        # guard pass with it, for values it had just loaded.
        assert asyncio.run(reload_if_settings_moved()) is None
        assert stats()["reloads"] == 0
        assert client.get("/healthz").status_code == 200


def test_a_settings_write_bumps_the_shared_row_once_per_transaction():
    """A document that moves three keys still moves the number once: readers compare values (#839)."""
    clear_settings_epoch()
    with TestClient(app):
        before = _row_epoch()
        moved = asyncio.run(apply_runtime_settings({
            "queue_global_depth": 3_333,
            "queue_per_key_depth": 77,
            "public_url": "https://stamp-test.example",
        }))
        assert len(moved) == 3
        assert _row_epoch() == before + 1
        assert applied_epoch() == before + 1


def test_the_per_key_doors_bump_the_shared_row():
    """The importer's per-key door and the Settings page's per-field Reset are writes too."""
    clear_settings_epoch()
    with TestClient(app):
        before = _row_epoch()
        asyncio.run(set_runtime_setting("queue_wait_timeout_s", 121.0))
        assert _row_epoch() == before + 1
        asyncio.run(clear_runtime_setting("queue_wait_timeout_s"))
        assert _row_epoch() == before + 2


def test_a_write_that_changes_nothing_does_not_bump_the_row():
    """#372's restated keys must not cost N workers a reload each.

    The Settings page posts its whole document, so almost every key in a save aimed at one field already
    holds that value. Those keys are validated and left untouched — no row, no statement, no bump — and a
    stamp that moved for them would make every other worker re-read the document and re-run #277's guard
    for values that did not change.
    """
    clear_settings_epoch()
    with TestClient(app):
        asyncio.run(apply_runtime_settings({"queue_global_depth": 2_000}))
        before = _row_epoch()
        moved = asyncio.run(apply_runtime_settings({"queue_global_depth": 2_000}))
        assert moved == {}
        assert _row_epoch() == before

        # An assignment whose value is unchanged issues no UPDATE, and the hook asks SQLAlchemy's own
        # question, so the two judgements agree by construction (#630's reasoning, moved here).
        async def _flush_without_change() -> None:
            async with get_session_factory()() as session:
                row = await session.get(Setting, "queue_global_depth")
                assert row is not None
                row.value_json = row.value_json
                session.add(row)
                await session.commit()

        asyncio.run(_flush_without_change())
        assert _row_epoch() == before


def test_a_rolled_back_settings_write_takes_its_bump_with_it():
    """A bump issued inside a transaction that never commits must be visible nowhere (#839)."""
    clear_settings_epoch()
    with TestClient(app):
        before = _row_epoch()

        async def _write_then_rollback() -> None:
            async with get_session_factory()() as session:
                session.add(Setting(key="public_url", value_json='"rolled-back"'))
                await session.flush()
                await session.rollback()

        asyncio.run(_write_then_rollback())
        assert _row_epoch() == before, "the bump must not outlive the write it announced"
        assert applied_epoch() == before
        assert asyncio.run(reload_if_settings_moved()) is None


def test_the_bulk_delete_path_bumps_the_shared_row():
    """ORM bulk statements bypass the flush, so the hook watches them too (#839's measured finding)."""
    clear_settings_epoch()
    with TestClient(app):
        asyncio.run(set_runtime_setting("pin_ttl_s", 900))
        before = _row_epoch()

        async def _bulk_delete() -> None:
            async with get_session_factory()() as session:
                await session.exec(Setting.__table__.delete().where(Setting.key == "pin_ttl_s"))
                await session.commit()

        asyncio.run(_bulk_delete())
        assert _row_epoch() == before + 1


def test_the_worker_that_wrote_does_not_pay_a_reload_for_its_own_write():
    """Adopting the bump on commit is what keeps a mismatch meaning *another* worker wrote."""
    clear_settings_epoch()
    with TestClient(app):
        asyncio.run(apply_runtime_settings({"queue_global_depth": 5_150}))
        assert applied_epoch() == _row_epoch()
        assert stats()["reloads"] == 0
        assert asyncio.run(reload_if_settings_moved()) is None
        assert stats()["reloads"] == 0


# --------------------------------------------------------------------------- another worker's write
def test_another_workers_save_is_applied_on_the_next_tick():
    """The bound #985 §1 asks for: one tick, not a restart.

    The other worker changed one row and bumped the stamp on its own connection, so this process saw
    neither the row nor a flush of its own — only the number, which is the whole mechanism.
    """
    clear_settings_epoch()
    with TestClient(app):
        stamp = _set_row_elsewhere("queue_global_depth", 4_242)
        assert get_settings().queue_global_depth != 4_242, (
            "this process must still hold its own value before its tick runs"
        )
        moved = asyncio.run(reload_if_settings_moved())
        assert moved == {"queue_global_depth": 4_242}
        assert get_settings().queue_global_depth == 4_242
        assert applied_epoch() == stamp
        assert asyncio.run(reload_if_settings_moved()) is None


def test_another_workers_reset_restores_the_env_default_here():
    """The half `load_runtime_settings()` cannot answer: a key whose row another worker deleted.

    That function applies the rows it finds and never reaches for an absent field, which is right at boot
    (the field then holds the environment's value) and wrong on a reload — this worker would go on serving
    an override another worker removed. A Reset-all on the other side therefore has to put every runtime
    field back to `Settings()` here too, which is #985 §1's worst shape: a security knob off in one
    process and still on in the other.
    """
    clear_settings_epoch()
    with TestClient(app):
        asyncio.run(apply_runtime_settings({"queue_global_depth": 6_001, "pin_ttl_s": 700}))
        _delete_all_rows_elsewhere()
        moved = asyncio.run(reload_if_settings_moved())
        assert moved is not None
        assert set(moved) >= {"queue_global_depth", "pin_ttl_s"}
        fresh = Settings()
        assert get_settings().queue_global_depth == fresh.queue_global_depth
        assert get_settings().pin_ttl_s == fresh.pin_ttl_s


def test_another_workers_timeout_edit_retires_the_clients_this_worker_built():
    """#529's revision is per-process, so a reload has to bump it here or this worker keeps the pool.

    `upstream_read_timeout` is read once, when a client is built (#529's third obstacle). Without the bump
    inside the reload, a second worker would dial with the old timeout for the life of the process even
    after its settings object said the new one.
    """
    clear_settings_epoch()
    with TestClient(app):
        before = runtime_revision()
        _set_row_elsewhere("upstream_read_timeout", 240.0)
        assert runtime_revision() == before
        moved = asyncio.run(reload_if_settings_moved())
        assert moved == {"upstream_read_timeout": 240.0}
        assert runtime_revision() == before + 1
        assert get_settings().upstream_read_timeout == 240.0


def test_another_workers_log_level_move_moves_this_workers_logging_stack():
    """#781's promise holds across workers: a saved level takes effect, not only on this process."""
    clear_settings_epoch()
    previous = get_settings().log_level
    with TestClient(app):
        _set_row_elsewhere("log_level", "debug")
        moved = asyncio.run(reload_if_settings_moved())
        # `_coerce` normalises the level the same way every write door does, so the row's lowercase word
        # arrives here as the level name the logging stack is set to.
        assert moved == {"log_level": "DEBUG"}
        assert get_settings().log_level == "DEBUG"
        assert logging.getLogger().level == logging.DEBUG
    apply_log_level(previous)  # the rest of this module must not inherit a DEBUG root logger


def test_the_pair_rule_is_re_enforced_after_a_reload():
    """#208 is a rule about what a process serves, so a reload re-checks it rather than trusting rows.

    No write door can persist this pair, but a database can still hold it: an older release's rows, a
    hand-edited file, or an environment that caps keyless traffic at 0 beside a stored `on`. A worker that
    reloaded the document and served keyless traffic with no cap would be the failure the rule exists for.
    """
    clear_settings_epoch()
    with TestClient(app):
        asyncio.run(apply_runtime_settings({
            "rate_limit_per_ip_unauth_per_min": 60,
            "allow_anonymous_access": True,
        }))
        assert get_settings().allow_anonymous_access is True
        _set_row_elsewhere("rate_limit_per_ip_unauth_per_min", 0)
        moved = asyncio.run(reload_if_settings_moved())
        assert moved == {
            "rate_limit_per_ip_unauth_per_min": 0,
            "allow_anonymous_access": False,
        }
        assert get_settings().allow_anonymous_access is False


def test_a_reset_here_leaves_the_stamp_alone():
    """The row that says a reset happened must survive the reset (#247's and #839's reason)."""
    clear_settings_epoch()
    with TestClient(app):
        asyncio.run(apply_runtime_settings({"public_url": "https://before-reset.example"}))
        before = _row_epoch()
        asyncio.run(reset_runtime_settings())
        assert _row_epoch() == before + 1, "a Reset deletes every Setting row; the stamp must remain"


def test_a_missing_row_makes_every_tick_reload():
    """No stamp is not evidence that nothing changed: reload, and keep reloading (#839's direction)."""
    clear_settings_epoch()
    with TestClient(app):
        engine = _worker_engine()
        try:
            with engine.begin() as conn:
                conn.execute(sa.text("DELETE FROM settingsepoch WHERE id = 1"))
        finally:
            engine.dispose()
        assert _row_epoch() is None
        before = stats()["reloads"]
        asyncio.run(reload_if_settings_moved())
        asyncio.run(reload_if_settings_moved())
        assert stats()["reloads"] == before + 2
        assert stats()["epoch_row_missing"] is True


def test_the_tick_reloads_without_being_leader_guarded():
    """A worker standing by on a lease cannot apply settings to its own process, so the loop is per-worker.

    Two workers run this same loop and neither holds a lease for it: applying settings is work on *this*
    process, so a standby worker would be a worker ignoring the rows it is serving.
    """
    clear_settings_epoch()
    with TestClient(app):
        stamp = _set_row_elsewhere("family_affinity_max_wait_s", 13.5)

        async def _scenario() -> None:
            task = asyncio.create_task(settings_reload_loop(interval_s=0.05))
            try:
                for _ in range(40):
                    await asyncio.sleep(0.05)
                    if get_settings().family_affinity_max_wait_s == 13.5:
                        break
                assert get_settings().family_affinity_max_wait_s == 13.5
                assert applied_epoch() == stamp
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        asyncio.run(_scenario())


def test_the_tick_keeps_running_after_a_quiet_pass():
    """The loop does not stop after a pass that found nothing, and does not die on a missing row.

    The failure this exists to prevent is a tick that ends quietly: a worker whose loop had exited keeps
    serving the settings it booted on, which is #985 §1 exactly, with no warning anywhere. So the check
    is that two passes happen on the interval and that a write landing after a quiet pass is still
    applied by a later one.
    """
    clear_settings_epoch()
    with TestClient(app):
        async def _scenario() -> None:
            task = asyncio.create_task(settings_reload_loop(interval_s=0.05))
            try:
                await asyncio.sleep(0.12)
                assert stats()["tick_checks"] >= 2
                _set_row_elsewhere("conv_ttl_s", 7_777)
                for _ in range(40):
                    await asyncio.sleep(0.05)
                    if get_settings().conv_ttl_s == 7_777:
                        break
                assert get_settings().conv_ttl_s == 7_777
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        asyncio.run(_scenario())


# --------------------------------------------------------------------------- the operator's read
def _admin_token() -> str:
    plaintext: str = generate_admin_token()

    async def _store() -> None:
        async with get_session_factory()() as session:
            admin = (await session.exec(
                select(User).where(User.username == "admin", User.deleted_at.is_(None))
            )).one()
            session.add(AdminApiToken(
                user_id=admin.id, token_hash=hash_token(plaintext), name="settings-epoch-test",
                created_at=utcnow(),
            ))
            await session.commit()

    asyncio.run(_store())
    return plaintext


def test_the_workers_route_reports_the_stamp_and_this_workers_copy():
    """`applied` behind `epoch` is how an operator sees a stale worker without a shell (#1176)."""
    with TestClient(app) as client:
        token = _admin_token()
        r = client.get("/admin/api/v1/workers", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["settings_epoch"] == _row_epoch()
        assert body["settings_applied_epoch"] == applied_epoch()
        assert body["settings_reload_interval_s"] == SETTINGS_RELOAD_INTERVAL_S

        asyncio.run(apply_runtime_settings({"public_url": "https://reported.example"}))
        body = client.get("/admin/api/v1/workers",
                          headers={"Authorization": f"Bearer {token}"}).json()
        assert body["settings_epoch"] == body["settings_applied_epoch"] > 0
