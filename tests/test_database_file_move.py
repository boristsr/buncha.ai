"""The one-shot SQLite filename move (#580's #586 ruling 1).

The rename moved the database file's name, and a file rename is the kind of change that looks harmless
and quietly installs an empty database: the app opens `buncha_ai.db`, finds nothing there, creates a
fresh schema, and boots healthy while the operator's history sits in a file nothing reads. Same shape as
the env prefix (#579) and the named compose volume (#582) — every one of them is a "wrong answer that
starts cleanly" failure.

So the move is code, not a line in a runbook, and it happens in `config.get_settings` rather than in
`lifespan`: the container's entrypoint runs `alembic upgrade head` before the app boots, `alembic/env.py`
resolves the URL through `get_settings()`, and a move written in the startup path would let alembic
migrate the empty file it just created.

This file is the half of the pair **#584** flips: here the move is asserted to happen; once #581's swap
is done and #584 lands, the same tests assert it no longer does, so a move left behind is a red test
rather than a permanent oddity.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from structlog.testing import capture_logs

from buncha_ai import config as config_module
from buncha_ai.config import (
    DB_NAME,
    DB_SIDECAR_SUFFIXES,
    LEGACY_DB_NAME,
    DatabaseFileMove,
    Settings,
    migrate_legacy_database_file,
)
from buncha_ai.main import log_database_file_moved

REPO = Path(__file__).resolve().parents[1]
ROUTER_SRC = REPO / "packages/router/src/buncha_ai"
NEW = "buncha_ai.db"
OLD = "llm_router.db"


# --------------------------------------------------------------------------- the names ---------

def test_the_filename_is_written_in_exactly_one_place():
    """`config.DB_NAME` is the only literal; the URL and the restore report both read it.

    Two spellings of the filename is how an app comes to open a database other than the one its
    runbook names, so the second one is the failure this forbids.
    """
    assert DB_NAME == NEW
    assert LEGACY_DB_NAME == OLD
    assert Settings(data_dir=Path("/data")).database_url.endswith(f"/{NEW}")

    preflight = (ROUTER_SRC / "restore_preflight.py").read_text(encoding="utf-8")
    assert f'DB_NAME = "{NEW}"' not in preflight, "restore_preflight must import config.DB_NAME, not restate it"
    assert "from .config import DB_NAME" in preflight


def test_the_sidecar_list_covers_what_sqlite_writes_beside_the_database():
    """A WAL is un-applied committed history: a move that skips it drops the last transactions.

    `-journal` is the rollback journal of non-WAL mode. Usually absent, but a database left mid-
    transaction by a hard kill has one, and leaving it behind detaches that transaction from the file it
    belongs to.
    """
    assert DB_SIDECAR_SUFFIXES == ("-wal", "-shm", "-journal")


# --------------------------------------------------------------------------- the move ---------

def test_the_legacy_file_moves_with_its_sidecars(tmp_path):
    """Old name present, new name absent: everything travels, and nothing is left behind."""
    (tmp_path / OLD).write_text("live database", encoding="utf-8")
    (tmp_path / f"{OLD}-wal").write_text("uncheckpointed history", encoding="utf-8")
    (tmp_path / f"{OLD}-shm").write_text("coordination file", encoding="utf-8")

    moved = migrate_legacy_database_file(tmp_path)

    assert moved == DatabaseFileMove(from_name=OLD, to_name=NEW, sidecars=("wal", "shm"))
    assert (tmp_path / NEW).read_text(encoding="utf-8") == "live database"
    assert (tmp_path / f"{NEW}-wal").read_text(encoding="utf-8") == "uncheckpointed history"
    assert sorted(p.name for p in tmp_path.iterdir()) == [NEW, f"{NEW}-shm", f"{NEW}-wal"]


def test_the_database_file_moves_before_its_sidecars(tmp_path, monkeypatch):
    """Order matters because a `-wal` whose database already answers to the new name gets claimed.

    Any process that opened `buncha_ai.db` mid-move would find a `-wal` belonging to the old name and
    replay it into a file that is being renamed. Main file first keeps that window empty.
    """
    seen: list[str] = []
    real_replace = config_module.os.replace

    def record_replace(source: Path, destination: Path) -> None:
        seen.append(Path(source).name)
        real_replace(source, destination)

    monkeypatch.setattr(config_module.os, "replace", record_replace)
    (tmp_path / OLD).write_text("db", encoding="utf-8")
    (tmp_path / f"{OLD}-wal").write_text("wal", encoding="utf-8")

    migrate_legacy_database_file(tmp_path)
    assert seen == [OLD, f"{OLD}-wal"]


def test_a_fresh_instance_moves_nothing(tmp_path):
    """A new deployment has neither file, and must not be told its database moved."""
    assert migrate_legacy_database_file(tmp_path) is None
    assert list(tmp_path.iterdir()) == []


def test_a_moved_instance_moves_nothing_on_the_next_boot(tmp_path):
    """The move is one boot, not every boot: the second run sees only the new name."""
    (tmp_path / NEW).write_text("db", encoding="utf-8")
    assert migrate_legacy_database_file(tmp_path) is None
    assert [p.name for p in tmp_path.iterdir()] == [NEW]


def test_two_databases_refuse_to_boot(tmp_path):
    """Both names present is a half-finished move, and the app will not pick a winner.

    A manual `cp`, a restore dropped in beside the live file, or a rollback of the previous attempt all
    produce this state. Guessing here boots the instance on the wrong history while looking healthy —
    the exact failure the move exists to prevent — so refusal is the only safe answer.
    """
    (tmp_path / NEW).write_text("the one alembic created", encoding="utf-8")
    (tmp_path / OLD).write_text("the one with the history", encoding="utf-8")

    with pytest.raises(RuntimeError) as excinfo:
        migrate_legacy_database_file(tmp_path)

    message = str(excinfo.value)
    assert NEW in message and OLD in message
    assert "#580" in message
    # Nothing was deleted: the operator decides, with both files still readable.
    assert (tmp_path / NEW).read_text(encoding="utf-8") == "the one alembic created"
    assert (tmp_path / OLD).read_text(encoding="utf-8") == "the one with the history"


def test_a_refusal_happens_before_anything_is_moved(tmp_path):
    """The check precedes the renames, so a confused instance loses nothing while it is sorted out.

    This is the quiet version of the half-finished move: the main file was renamed by hand and its
    un-applied history was left behind, so the WAL beside `buncha_ai.db` belongs to a database this app
    is no longer opening.
    """
    (tmp_path / NEW).write_text("db", encoding="utf-8")
    (tmp_path / f"{OLD}-wal").write_text("wal", encoding="utf-8")
    with pytest.raises(RuntimeError) as excinfo:
        migrate_legacy_database_file(tmp_path)
    assert f"{OLD}-wal" in str(excinfo.value)
    assert (tmp_path / f"{OLD}-wal").exists()
    assert not any((tmp_path / f"{NEW}{suffix}").exists() for suffix in DB_SIDECAR_SUFFIXES)


def test_a_stray_sidecar_with_no_database_is_not_a_refusal(tmp_path):
    """Debris is not ambiguity: there is no history to choose between, so the boot is not blocked."""
    (tmp_path / f"{OLD}-shm").write_text("stray", encoding="utf-8")
    assert migrate_legacy_database_file(tmp_path) is None
    assert (tmp_path / f"{OLD}-shm").exists(), "nothing here deletes a file it does not own"


# --------------------------------------------------------------------------- the startup line ---------

def _logger():
    import structlog

    return structlog.get_logger()


def test_the_boot_that_moved_says_so_in_the_log(monkeypatch):
    """The operator is owed one line naming the file that moved, because they may back it up by path."""
    monkeypatch.setattr(
        config_module,
        "_DATABASE_FILE_MOVE",
        DatabaseFileMove(from_name=OLD, to_name=NEW, sidecars=("wal",)),
    )
    with capture_logs() as logs:
        log_database_file_moved(_logger())

    lines = [entry for entry in logs if entry["event"] == "database_file_moved"]
    assert len(lines) == 1, logs
    line = lines[0]
    assert line["from_name"] == OLD
    assert line["to_name"] == NEW
    assert line["sidecars"] == ["wal"]
    assert "#580" in line["note"]
    # `warning`: a line that appears once ever and says *your database moved* is the thing to read.
    assert line["log_level"] == "warning"


def test_a_boot_with_nothing_to_move_says_nothing(monkeypatch):
    """The line appears exactly once ever, so its absence is the normal state, not a missing check."""
    monkeypatch.setattr(config_module, "_DATABASE_FILE_MOVE", None)
    with capture_logs() as logs:
        log_database_file_moved(_logger())
    assert [entry for entry in logs if entry["event"] == "database_file_moved"] == []


# --------------------------------------------------------------------------- #584's flip ---------

def test_the_move_and_its_notice_both_point_at_the_ticket_that_deletes_them():
    """A compatibility path nobody writes down a deletion for is a path nobody deletes.

    #584 deletes the env shim and this move together, because once #581's swap is done neither has a job
    left. The pointers live in the source rather than in a plan document so they survive a fresh clone:
    whoever removes the code finds the tests to flip, and whoever finds the tests finds the code to remove.
    """
    config_src = (ROUTER_SRC / "config.py").read_text(encoding="utf-8")
    main_src = (ROUTER_SRC / "main.py").read_text(encoding="utf-8")
    move_docstring = config_src[config_src.index("def migrate_legacy_database_file") :]
    assert "#584 deletes this function" in move_docstring
    assert "#584 deletes this with the move itself" in main_src[main_src.index("def log_database_file_moved") :]
    # The test that flips is named here so the pair is discoverable from either end.
    assert "tests/test_database_file_move.py" in move_docstring
