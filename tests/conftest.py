"""Test fixtures: isolated temp data dir + deterministic bootstrap admin + #148 per-module isolation.

Runs before test modules import the app, so settings are built from these env vars.
"""
from __future__ import annotations

import asyncio
import fcntl
import glob
import hashlib
import logging
import os
import re
import sqlite3
import sys
from pathlib import Path

BASE_TEST_DIR = "/tmp/opencode/buncha_ai_tests"


def _data_dir() -> str:
    """One data directory per checkout, so concurrent runs in different worktrees do not queue.

    #148's rule is that a pytest session must not share a database with another: conftest wipes
    `*.db*` under this directory and recreates the schema per module, so two sessions on one
    directory delete tables out from under each other and *both* runs fail. That rule is per
    database, not per machine — and every checkout has its own. Keying the directory on the
    checkout's resolved path therefore keeps the corruption guard intact while dropping the only
    reason two worktrees had to take turns.

    The suffix is a hash of that path, not a guess at uniqueness: two worktrees of one repository
    have different paths but can share a basename, and a collision here would reintroduce exactly
    the corruption #148 was written against. Override with `BUNCHA_AI_TEST_DATA_DIR` to point the
    suite somewhere specific.
    """
    override = os.environ.get("BUNCHA_AI_TEST_DATA_DIR")
    if override:
        return override
    root = Path(__file__).resolve().parent.parent
    slug = re.sub(r"[^a-z0-9_.-]+", "-", root.name.lower()).strip("-.") or "checkout"
    return os.path.join(BASE_TEST_DIR, f"{slug}-{hashlib.sha1(str(root).encode()).hexdigest()[:8]}")


DATA_DIR = _data_dir()
os.environ["BUNCHA_AI_DATA_DIR"] = DATA_DIR
os.environ["BUNCHA_AI_SESSION_SECRET"] = "test-session-secret-change-me"
# #247 splits the secrets; the suite runs with both configured, which is also what a production
# deployment should look like. engine_keys' own tests unset the engine one to exercise the
# legacy derivation.
os.environ["BUNCHA_AI_ENGINE_SECRET"] = "test-engine-secret-change-me"
os.environ["BUNCHA_AI_COOKIE_SECURE"] = "false"
os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_USERNAME"] = "admin"
os.environ["BUNCHA_AI_BOOTSTRAP_ADMIN_PASSWORD"] = "admin-pass-123"
# Keep the suite hermetic: signup validates email syntax only, never a live MX lookup.
# The deliverability path itself is covered by dedicated tests that stub the resolver.
os.environ["BUNCHA_AI_EMAIL_CHECK_DELIVERABILITY"] = "false"
# Short SSE keep-alive interval so streaming tests can observe injection quickly.
os.environ["BUNCHA_AI_KEEPALIVE_INTERVAL_S"] = "1"
# Keep the suite hermetic (#212): the per-address buckets are process-local and the test client
# presents one address, so a default-on cap would throttle the suite itself. The limiter's own
# tests set their limits explicitly, and the shipped default is asserted from the field default
# rather than from the process settings.
os.environ["BUNCHA_AI_RATE_LIMIT_PER_IP_UNAUTH_PER_MIN"] = "0"
os.environ["BUNCHA_AI_RATE_LIMIT_PER_IP_PER_MIN"] = "0"
# Same reasoning for the failed-sign-in guard (#244): its address bucket would otherwise cap the
# suite, which presents one address. Its tests set the knobs explicitly; the shipped defaults are
# asserted from the field defaults.
os.environ["BUNCHA_AI_LOGIN_IP_LIMIT_PER_MIN"] = "0"
# Same again for the sign-up cap (#290): it is the same process-local bucket on the same single test
# address, and most of the suite's signup tests create several accounts in one module.
os.environ["BUNCHA_AI_SIGNUP_IP_LIMIT_PER_MIN"] = "0"
# And for the sign-up budget for the whole deployment (#452), which needs this more than the two above:
# it is keyed on nothing, so the suite's own account creation is exactly what would spend it — one
# budget across every test module instead of one per address. Its tests set it explicitly.
os.environ["BUNCHA_AI_SIGNUP_GLOBAL_LIMIT_PER_MIN"] = "0"

os.makedirs(DATA_DIR, exist_ok=True)
# One pytest session per data directory (#148): the wipe below and the per-module re-creation target
# this directory's DB path, so a second concurrent session on the same directory silently deletes
# tables out from under the first (both runs corrupt). The directory is per checkout, so this blocks
# only the runs that would really collide. The flock is held for the process lifetime.
_session_lock = open(os.path.join(DATA_DIR, ".pytest.lock"), "w")  # noqa: SIM115 -- flock handle held for the process lifetime (#148)
try:
    fcntl.flock(_session_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit(
        f"another pytest session is using {DATA_DIR} (this checkout's test data dir); "
        "run batches in this checkout one at a time, or set BUNCHA_AI_TEST_DATA_DIR"
    ) from None

for _f in glob.glob(os.path.join(DATA_DIR, "*.db*")):
    os.remove(_f)

from buncha_ai.config import Settings, get_settings  # noqa: E402

# Isolate the suite from a developer's repo-root `.env`. pydantic-settings would otherwise
# read it, leaking real bootstrap creds/secret into tests (and breaking ones that
# deliberately unset those vars). Disabling env_file keeps the suite hermetic.
Settings.model_config = {**Settings.model_config, "env_file": None}
get_settings.cache_clear()


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _release_server_names():
    """Tombstone any still-active servers after each test.

    The active-scoped unique index (``ix_server_name_active``) is a real DB constraint that
    persists for the whole session, but several test modules reuse fixed server names
    ("direct", "tun", …) across test functions. Tombstoning leftovers excludes them from the
    index, so every test starts from a clean active-server slate and names never collide.
    Done with a plain sqlite3 connection (the app's pooled connections are all returned by
    teardown, so no writer is held open) to stay independent of the async test loop.
    """
    yield
    db = os.path.join(DATA_DIR, "buncha_ai.db")
    if not os.path.exists(db):
        return
    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE server SET deleted_at = datetime('now') WHERE deleted_at IS NULL")
        con.commit()
    except sqlite3.Error:  # pragma: no cover - best-effort cleanup for DB-less unit tests
        pass
    finally:
        con.close()


def _fold_wal(db: str) -> tuple[int, int]:
    """Fold a database's write-ahead log into the main file: `(busy, pages_left_in_log)`.

    A plain sqlite3 connection in autocommit, so this leaves nothing open when it returns — that is the
    whole point of it, since a pooled async connection is what holds a read mark. Best-effort by design:
    a reader somebody is still holding is that holder's business, and a fold that cannot finish must not
    fail the suite. `(-1, -1)` means the file was not a database this could checkpoint.
    """
    con = sqlite3.connect(db, timeout=5.0)
    try:
        busy, pages = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[:2]
        return int(busy or 0), int(pages or 0)
    except sqlite3.Error:  # pragma: no cover - DB-less unit tests have no file to fold
        return -1, -1
    finally:
        con.close()


@pytest.fixture(autouse=True, scope="module")
def _fold_the_write_ahead_log():
    """Fold the suite's log at every module boundary (#1182).

    #148's isolation gives the whole session one file-backed database, and nothing on the write path
    folds its log, so frames from every module's writes stay in `-wal` until the file is tens of
    megabytes. Measured on the quick set: `wal_checkpoint(TRUNCATE)` reported busy after 26 module
    boundaries with the log between 396 and 4,544 pages. The module that pays for it is
    `tests/test_retention_compact.py`, because #716's job folds the log before it measures — a fold over
    a log that size is slow enough to overlap a pooled read or a background loop's write, so it returns
    busy, the job answers `readers_open`, and the route test's shutdown dies on `database is locked`.
    `readers_open` is the right answer for a router with an open reader; it is the wrong answer for a
    test that only needs to know what a *quiet* database looks like.

    Folding at the boundary keeps each module's log the size of that module's work, which is what those
    tests measure. It belongs here rather than in the retention file because the growth is the suite's,
    and any module that folds the log or measures the file inherits it.
    """
    yield
    db = os.path.join(DATA_DIR, "buncha_ai.db")
    if os.path.exists(db):
        _fold_wal(db)


def _reset_runtime_settings() -> None:
    """Put the live `Settings` object back to what a fresh boot would carry (#1019).

    Runtime settings are stored rows applied with `setattr` to the one `lru_cache`d instance
    (`config.get_settings`, `settings_runtime.apply_runtime_settings`), so a test that writes one
    through `POST /settings` — or edits the object directly, which many suites do to set a timeout or
    a limit — leaves that value in charge for every module that runs afterwards. #148 already rebuilds
    the database per module, which deletes the stored row, but nothing reset the object, so the row
    and the object disagreed while the next module ran.

    Measured before this existed: `pytest tests/test_body_bounds.py tests/test_page_locale_gaps.py -p
    no:randomly` fails on #546's page guard with `landing.html: … not in the catalog and no gap
    declares them: Galloping` — the instance name that test posted, rendered into the landing page's
    `h1` under the guard's fixture locale. Any ordering under `pytest-randomly` can produce that, on a
    template nobody changed.

    The values come from a fresh `Settings()`, i.e. the environment plus the field defaults, which is
    what `settings_runtime.defaults()` answers for runtime keys and what `load_runtime_settings()`
    would find with no stored rows. The logging stack is moved with the `log_level` field, because
    that field alone is not the whole job (#781): the root logger and structlog's filter hold their own
    levels.
    """
    from buncha_ai.logging_config import apply_log_level

    fresh = Settings()
    settings = get_settings()
    for name in Settings.model_fields:
        setattr(settings, name, getattr(fresh, name))
    if logging.getLevelName(logging.getLogger().level) != fresh.log_level:
        apply_log_level(fresh.log_level)


@pytest.fixture(autouse=True, scope="module")
def _isolate_module():
    """#148 per-file isolation: every test module starts with a fresh schema and fresh
    process state, exactly as it would running standalone.

    The session DB is shared across files and was only tombstoned per-test for servers, so
    leaks were order-dependent (the #148 repros): users/keys/models/requestlogs carried over
    (missing or extra bootstrap admins, analytics counting another file's rows), and every
    in-memory structure keyed by server id — scheduler, metrics, last-used, pins, warmth,
    health failure state — outlived the server it described. Recreating the schema resets the
    AUTOINCREMENT ids, so without clearing those registries the next module's server 1 would
    read the previous module's cached state; warmth's asyncio.Locks are bound to a dead event
    loop outright.

    The bootstrap admin is seeded with the app's own ``bootstrap_admin()`` — the same call
    startup makes — so ``_admin_id``-style helpers work whatever ran first, and app startup
    then skips creation because a user already exists: the standalone behavior. The log
    writer's buffer is reset before the wipe so rows a previous module enqueued but never
    flushed cannot land in the next module's counts.
    """
    asyncio.run(_fresh_world())


async def _fresh_world() -> None:
    # Deferred imports: conftest must set the test env before any app module is imported.
    from sqlmodel import SQLModel

    from buncha_ai import models, schema_gate  # noqa: F401  (models registers every table on SQLModel.metadata)
    from buncha_ai.admin import login_guard
    from buncha_ai.bootstrap import bootstrap_admin
    from buncha_ai.db import get_engine
    from buncha_ai.monitor.health import clear_health_state
    from buncha_ai.proxy import ratelimit
    from buncha_ai.proxy.admission_cache import clear as clear_admission_cache
    from buncha_ai.proxy.admission_cache import register_write_hooks
    from buncha_ai.proxy.eligibility import clear_owner_gate_cache
    from buncha_ai.proxy.route_gaps import route_gaps
    from buncha_ai.proxy.upstream_clients import close_all as close_upstream_clients
    from buncha_ai.proxy.upstream_clients import register_write_hooks as register_upstream_write_hooks
    from buncha_ai.routing import warmth
    from buncha_ai.routing.conversation import conversation_registry
    from buncha_ai.routing.last_used import last_used_registry
    from buncha_ai.routing.log_writer import init_log_queue
    from buncha_ai.routing.metrics import metrics_registry
    from buncha_ai.routing.pins import pin_table
    from buncha_ai.routing.prewarm import reset as reset_prewarm
    from buncha_ai.routing.residency import residency_planner
    from buncha_ai.routing.scheduler import scheduler_registry
    from buncha_ai.settings_epoch import clear as clear_settings_epoch
    from buncha_ai.settings_epoch import register_settings_write_hooks
    from buncha_ai.worker_lease import reset_local_leases

    init_log_queue()  # drop the previous module's buffered, unflushed rows
    _reset_runtime_settings()  # #1019: stored rows go with the schema; the live object goes here
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)
        await conn.run_sync(SQLModel.metadata.create_all)
        # #257: startup now refuses a database whose stamped revision is not the chain head, so the
        # test world is stamped the way a migrated deployment is. The gate's other states — empty,
        # unstamped, behind, forward-filled — need their own database files and are covered in
        # tests/test_schema_gate.py.
        await conn.run_sync(schema_gate.stamp_head)
    scheduler_registry.clear()
    metrics_registry.clear()
    last_used_registry.clear()
    conversation_registry.clear()  # #165: per-file isolation of the conversation identity tree
    residency_planner.clear()  # #165 Phase 2b: shadow residency state is per-file too
    warmth.reset()  # also drops asyncio.Locks bound to a previous module's event loop
    clear_health_state()
    ratelimit.reset_rate_limiter()  # #212: token buckets are process-local and per-file state
    login_guard.reset_login_guard()  # #244: same, for the failed-sign-in guard's counters
    route_gaps.clear()  # #234: routing's memory is keyed by server id too, and ids restart with the schema
    clear_owner_gate_cache()  # #395: so does the parked-owner set, which is keyed by user id
    clear_admission_cache()  # #630: and the admission read-set, whose ids restart with the schema too
    register_write_hooks()  # #630: the hooks that invalidate it are class-level and process-wide
    # #529: the outbound clients are process state keyed by server id, and ids restart with the schema.
    # Closing them is tidiness rather than correctness — `upstream_clients._identity` means a recycled id
    # can never dial the previous file's machine — but the sockets underneath belong to servers that no
    # longer exist, and one test file's live client should not outlive it.
    await close_upstream_clients()
    register_upstream_write_hooks()  # #529: class-level and process-wide, same reason as #630's
    # #1176 stage 2: the settings stamp's hooks are class-level too, and this process's belief in the
    # shared row has to go with the schema — a test that starts after another module's lifespan must not
    # think it has applied an epoch the new file's row does not hold.
    clear_settings_epoch()
    register_settings_write_hooks()
    reset_prewarm()  # #334: the pre-warm's decline memo is keyed by server id, and ids restart too
    reset_local_leases()  # #985: the workerlease row goes with the schema; drop the local holder map too
    await pin_table.load()  # reload from the just-wiped DB → empties the in-memory pin cache
    await bootstrap_admin()  # deterministic admin, same shape as the startup call


# --- #354: keep the `slow` tags honest -------------------------------------------
# The quick/long split is made by measurement, so the measurement has to stay visible while the
# suite runs. A test that drifts past 1 s and carries no `slow` marker is a long-set candidate:
# listing them at the end of a run is what stops the tags rotting as tests get slower, without
# needing a CI job to notice. Suppressed when `--durations` was asked for, because that table
# already says the same thing more precisely.
_LONG_HINT_S = 1.0
_long_candidates: list[tuple[float, str]] = []


# --- CI: a failing test names itself in the check run --------------------------------
# GitHub Actions reads `::error ...::` workflow commands from a step's stdout and turns them into
# check-run annotations -- the line the PR's Checks tab and the API show without opening the raw log.
# Without this, a red `make test-quick`/`make test-long` leaves only "Process completed with exit
# code 2" on the check run, so the failing test's name is buried in a log that needs elevated rights
# to download. Active only under Actions, so a developer's local output is unchanged.
def _github_escape(text: str) -> str:
    """Workflow-command **data** escaping (the message after `::`)."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _github_escape_property(text: str) -> str:
    """Workflow-command **property** escaping (`key=value` before `::`).

    Same as data escaping plus `:` and `,` (`actions/core.escapeProperty`). A pytest nodeid always
    contains `::` (`tests/x.py::test_y`) and parametrized ids can contain commas, so an unescaped
    title would make the command parser end the property list at the wrong separator.
    """
    return _github_escape(text).replace(":", "%3A").replace(",", "%2C")


def _annotate_github_failure(report) -> None:
    crash = getattr(report.longrepr, "reprcrash", None)
    message = getattr(crash, "message", None) or "test failed"
    # The nodeid's first segment is already repo-relative; an absolute path in `file=` does not attach
    # the annotation to the file on GitHub.
    where = report.nodeid.split("::", 1)[0]
    line = getattr(crash, "lineno", None) or 1
    title = f"FAILED {report.nodeid}"
    sys.__stdout__.write(
        f"::error file={_github_escape_property(str(where))},line={int(line)},"
        f"title={_github_escape_property(title)}::{_github_escape(message)}\n"
    )
    sys.__stdout__.flush()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = (yield)
    if (
        report.when == "call"
        and report.duration >= _LONG_HINT_S
        and not item.get_closest_marker("slow")
    ):
        _long_candidates.append((report.duration, item.nodeid))
    if report.failed and os.environ.get("GITHUB_ACTIONS") == "true":
        _annotate_github_failure(report)
    return report


def pytest_sessionfinish(session, exitstatus):
    if not _long_candidates or getattr(session.config.option, "durations", None) is not None:
        return
    terminal = session.config.pluginmanager.get_plugin("terminalreporter")
    if terminal is None:  # e.g. `-p no:terminal`
        return
    _long_candidates.sort(reverse=True)
    terminal.write_line("")
    terminal.write_line(
        f"#354: {len(_long_candidates)} untagged tests took >= {_LONG_HINT_S} s "
        "— candidates for `-m slow`:"
    )
    for duration, nodeid in _long_candidates[:10]:
        terminal.write_line(f"  {duration:6.2f}s  {nodeid}")
    if len(_long_candidates) > 10:
        terminal.write_line(f"  … and {len(_long_candidates) - 10} more; --durations=0 lists them all")
