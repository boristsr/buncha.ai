"""The one-shot SQLite filename move (#580's #586 ruling 1): deleted by #584.

The rename moved the database file's name, and a file rename is the kind of change that looks harmless
and quietly installs an empty database: the app opens `buncha_ai.db`, finds nothing there, creates a
fresh schema, and boots healthy while the operator's history sits in a file nothing reads. Same shape as
the env prefix (#579) and the named compose volume (#582) — every one of them is a "wrong answer that
starts cleanly" failure.

So the move was code, not a line in a runbook, and it lived in `config.get_settings` rather than in
`lifespan`: the container's entrypoint runs `alembic upgrade head` before the app boots, `alembic/env.py`
resolves the URL through `get_settings()`, and a move written in the startup path would have let alembic
migrate the empty file it just created.

#581 proved the swap on the live deployments — router.example's `/data` holds `buncha_ai.db` and no
`llm_router.db` — and #584 deleted the move. This is the flipped half of that pair, written before the
deletion as promised: a leftover move is a red test here, and the one old-named file an operator might
still have lying around is asserted to be inert debris — not moved, not refused, just a file the app
never opens.
"""
from __future__ import annotations

from pathlib import Path

from buncha_ai import config as config_module
from buncha_ai import main as main_module
from buncha_ai.config import DB_NAME, Settings, get_settings

REPO = Path(__file__).resolve().parents[1]
ROUTER_SRC = REPO / "packages/router/src/buncha_ai"
NEW = "buncha_ai.db"
OLD = "llm_router.db"


# --------------------------------------------------------------------------- the names ---------

def test_the_filename_is_written_in_exactly_one_place():
    """`config.DB_NAME` is the only literal; the URL and the restore report both read it.

    Two spellings of the filename is how an app comes to open a database other than the one its
    runbook names. #584 removed the second spelling as a constant; the rename itself stays in the
    comment above `DB_NAME` as history, not as a name anything reads.
    """
    assert DB_NAME == NEW
    assert Settings(data_dir=Path("/data")).database_url.endswith(f"/{NEW}")

    preflight = (ROUTER_SRC / "restore_preflight.py").read_text(encoding="utf-8")
    assert f'DB_NAME = "{NEW}"' not in preflight, "restore_preflight must import config.DB_NAME, not restate it"
    assert "from .config import DB_NAME" in preflight


def test_the_move_is_gone():
    """#584's deletions, asserted from outside: no symbol of the move survives.

    The move was the function, the record of what it did, the accessor the startup line read, and the
    old filename constant. Anything here that still exists means the deletion was half-done, and a
    half-deleted compatibility path reads like support the project no longer gives.
    """
    for name in ("LEGACY_DB_NAME", "DB_SIDECAR_SUFFIXES", "DatabaseFileMove",
                 "migrate_legacy_database_file", "database_file_move", "_DATABASE_FILE_MOVE"):
        assert not hasattr(config_module, name), name
    assert not hasattr(main_module, "log_database_file_moved")
    lifespan_src = Path(main_module.__file__).read_text(encoding="utf-8")
    assert "database_file_moved" not in lifespan_src


# --------------------------------------------------------------------------- inertness ---------

def test_the_boot_no_longer_moves_an_old_named_file(tmp_path, monkeypatch):
    """The point of the flip: `get_settings()` — where the move used to happen — leaves debris alone.

    Run through the real cached settings path because that is the path the container's entrypoint and
    every script share, and it is where the move used to be. The old file stays exactly where it is:
    #584 deletes the move, it does not delete the operator's file. The cache is cleared around the call
    either way, so no other test sees an instance pointed at this directory.
    """
    monkeypatch.setenv("BUNCHA_AI_DATA_DIR", str(tmp_path))
    (tmp_path / OLD).write_text("the one with the history", encoding="utf-8")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.data_dir == tmp_path
        assert settings.database_url.endswith(f"/{NEW}")
        assert (tmp_path / OLD).read_text(encoding="utf-8") == "the one with the history"
        assert not (tmp_path / NEW).exists(), "get_settings must not create, rename, or open anything"
    finally:
        get_settings.cache_clear()


def test_two_databases_no_longer_refuse(tmp_path):
    """The old refusal went with the move: `Settings` names one file and opens that one.

    A build before #584 stopped at `buncha_ai.db` beside `llm_router.db*` because the move could not
    pick a winner. Now there is nothing to pick: the URL names the live file, the debris is inert, and
    tidying it up is the operator's `rm` — decided by a person who knows which history they kept,
    not guessed by a boot.
    """
    (tmp_path / NEW).write_text("the live database", encoding="utf-8")
    (tmp_path / OLD).write_text("the old one", encoding="utf-8")
    settings = Settings(data_dir=tmp_path)
    assert settings.database_url.endswith(f"/{NEW}")
    assert (tmp_path / OLD).read_text(encoding="utf-8") == "the old one"
    assert (tmp_path / NEW).read_text(encoding="utf-8") == "the live database"


def test_the_old_name_appears_in_source_only_as_history():
    """The lowercase filename is allowed in comments as the record of the rename, but nothing reads it.

    This is the db-name half of `test_the_retired_prefix_is_named_in_this_test_alone`
    (`tests/test_env_prefix_shim.py`): no constant, no attribute, no code path may carry the old
    filename — a comment naming what was renamed is documentation, the thing it points at is the rot.
    """
    offenders: list[Path] = []
    for path in ROUTER_SRC.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if any(f'"{OLD}"' in line or f"'{OLD}'" in line for line in text.splitlines()):
            offenders.append(path)
    assert offenders == [], offenders
