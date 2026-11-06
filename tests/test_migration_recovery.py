"""#257 part 2: `alembic upgrade head` repairs a schema whose objects already exist.

Before this, a revision assumed it was running against exactly the schema its predecessor left. A
database that `create_all` had half-brought forward — the release's new tables present, its new
columns absent, the revision row still where the old release left it — therefore made the documented
remedy useless in both directions: `upgrade head` died with `table sessionepoch already exists` on
the first revision of the span, and the columns behind it were never added.

Each test drives Alembic's own API against a real SQLite file, because the whole claim is about what
`upgrade head` does to a file rather than about what one revision's Python reads like. Part 1's gate
(`tests/test_schema_gate.py`) refuses these same states at boot; the repair below is what makes the
refusal an instruction rather than a dead end.
"""
from __future__ import annotations

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from db_states import (
    ALEMBIC_DIR,
    LEGACY_LEDGER_COLUMNS,
    OLD_REVISION,
    VERSIONS_DIR,
    columns_of,
    drop_table,
    forward_fill,
    full_schema,
    indexes_of,
    isolated_database,
    revision_of,
    stamp,
    sync_engine,
    tables_of,
)
from llm_router import schema_gate
from llm_router.main import app
from llm_router.schema_migrations import SKIP_PREFIX

# The tables the dev router's `create_all` had already made while its columns were missing, in the
# order the chain creates them: #219's session epoch, #246's server edits, #288's account edits.
LEGACY_NEW_TABLES = ("sessionepoch", "serveredit", "accountedit")


def _alembic(action: str, revision: str = "head") -> None:
    """Run one Alembic command against the database the isolated app would open.

    Built without `alembic.ini` on purpose: `env.py` only reads the log configuration when a config
    file is present, and `fileConfig()` would disable the suite's existing loggers for every module
    that runs afterwards. `env.py` takes the URL from the app's settings either way, which is what
    the isolation in `db_states` points at this directory.
    """
    config = Config()
    config.set_main_option("script_location", str(ALEMBIC_DIR))
    getattr(command, action)(config, revision)


def _skips(captured: str) -> list[str]:
    return [line for line in captured.splitlines() if SKIP_PREFIX in line]


def _gaps(db) -> dict[str, list[str]]:
    """What the file is missing against this build's models — the same compare the gate makes."""
    with sync_engine(db) as engine, engine.connect() as conn:
        missing, _extra = schema_gate.schema_gaps(conn)
    return missing


# --------------------------------------------------------------------------- a clean database
def test_upgrade_from_an_empty_file_builds_the_schema_the_models_describe(tmp_path, capsys):
    """The baseline path is untouched by the guards: everything is created, nothing is skipped."""
    with isolated_database(tmp_path) as db:
        assert not db.exists()
        _alembic("upgrade", "head")

        assert _skips(capsys.readouterr().out) == [], "a clean run has nothing already present"
        assert _gaps(db) == {}, "the chain must produce the schema the models describe"
        assert revision_of(db) == schema_gate.head_revision()


def test_upgrade_head_on_a_migrated_database_replays_nothing(tmp_path, capsys):
    """A restart after a redeploy of the same image must stay a no-op (§6's upgrade semantics)."""
    with isolated_database(tmp_path) as db:
        _alembic("upgrade", "head")
        capsys.readouterr()

        _alembic("upgrade", "head")
        assert _skips(capsys.readouterr().out) == [], "the revision row is at head, so no step runs"
        assert _gaps(db) == {}
        assert revision_of(db) == schema_gate.head_revision()


# --------------------------------------------------------------------------- the reported state
def test_upgrade_head_repairs_the_forward_filled_database(tmp_path, capsys):
    """Comment 7198's database, made recoverable.

    Built the way it arose: every table this build's models describe, the ledger columns that the
    newer releases added dropped again (`create_all` never alters a table, so they were never
    added), and the revision row left at the older release. `upgrade head` used to abort on the
    first of those tables; now it skips what exists and adds what does not.
    """
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            # #284's badge column is on `server`, not the ledger, so it is dropped from its own table.
            forward_fill(engine, "requestlog", LEGACY_LEDGER_COLUMNS)
            forward_fill(engine, "server", ("insecure_transport",))
            stamp(engine, OLD_REVISION)

        _alembic("upgrade", "head")
        out = capsys.readouterr().out

        # The columns the router was 500ing over are there now, and the revision says so.
        assert _gaps(db) == {}, "the repair must leave nothing the models still want"
        assert revision_of(db) == schema_gate.head_revision()
        assert set(LEGACY_LEDGER_COLUMNS) <= columns_of(db, "requestlog")
        assert "insecure_transport" in columns_of(db, "server"), "#284's badge column is on `server`"

        # The tables `create_all` had already made are reported as skipped, not silently ignored.
        for table in LEGACY_NEW_TABLES:
            assert any(table in line for line in _skips(out)), f"{table} was neither created nor skipped"

        # And part 1's gate now lets this router boot: refusal plus repair is the whole fix.
        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200


def test_a_repair_reports_every_object_it_declined_to_touch(tmp_path, capsys):
    """Silence is the trap: an upgrade that did nothing must not read like one that fixed the file."""
    with isolated_database(tmp_path) as db:
        _alembic("upgrade", "head")
        capsys.readouterr()

        # Stamp it back to the old release without changing the schema: every revision in that span
        # now finds its objects present, so the whole run is skips.
        with sync_engine(db) as engine:
            stamp(engine, OLD_REVISION)
        _alembic("upgrade", "head")
        out = capsys.readouterr().out

        skips = _skips(out)
        assert skips, "a run that applied nothing has to say so"
        assert any("create_table on sessionepoch" in line for line in skips)
        assert any("add_column on requestlog" in line for line in skips)
        assert _gaps(db) == {}
        assert revision_of(db) == schema_gate.head_revision()


# --------------------------------------------------------------------------- the whole chain, both ways
@pytest.mark.slow  # long set (#354): >= 1 s measured
def test_downgrade_to_base_then_upgrade_head_round_trips(tmp_path, capsys):
    """Every downgrade in the chain runs against a schema that holds its objects, then rebuilds it.

    This is the regression guard for the guards: a revision whose drop path raises on a missing
    object, or whose create path cannot re-create what its own downgrade removed, fails here.
    """
    with isolated_database(tmp_path) as db:
        _alembic("upgrade", "head")
        _alembic("downgrade", "base")

        assert tables_of(db) == {"alembic_version"}, "base must leave only the revision row"
        assert revision_of(db) is None

        _alembic("upgrade", "head")
        assert _gaps(db) == {}
        assert revision_of(db) == schema_gate.head_revision()


def test_downgrading_past_a_column_that_is_already_gone_skips_it(tmp_path, capsys):
    """The other direction of the same collision: a downgrade must not die on what isn't there.

    A database missing a column and stamped at head arises from a partial downgrade, or from a
    release that was applied as tables-only in reverse. #211's `warm_gate_ms` is dropped by hand, so
    that revision's own downgrade finds the column absent — the case that used to abort.
    """
    with isolated_database(tmp_path) as db:
        _alembic("upgrade", "head")
        with sync_engine(db) as engine:
            forward_fill(engine, "requestlog", ("warm_gate_ms",))
        capsys.readouterr()

        _alembic("downgrade", "a9c4e6b2d8f3")
        out = capsys.readouterr().out

        assert any("warm_gate_ms" in line for line in _skips(out)), "the absent column was reported"
        assert "warm_gate_ms" not in columns_of(db, "requestlog")
        assert "gap_reason" not in columns_of(db, "requestlog"), "its own downgrade still ran"
        assert revision_of(db) == "a9c4e6b2d8f3"

        # Coming forward again re-adds it, so the state is walkable in both directions.
        _alembic("upgrade", "head")
        assert "warm_gate_ms" in columns_of(db, "requestlog")
        assert _gaps(db) == {}


def test_the_partial_unique_indexes_are_dropped_and_recreated_by_name(tmp_path):
    """#142's active-scoped uniqueness is built with raw SQL, so its guard has to cover it too.

    #257's raw-`CREATE UNIQUE INDEX` revisions are the ones Alembic cannot express through
    `op.create_index`; they now go through `create_index_if_missing(..., partial_where=...)`, which
    means a re-run over a schema that already carries them is a skip rather than
    `index ix_user_username_active already exists`.
    """
    with isolated_database(tmp_path) as db:
        _alembic("upgrade", "c7d4e1f0a8b2")
        assert "ix_user_username_active" in indexes_of(db, "user")
        assert "ix_user_username" not in indexes_of(db, "user")
        assert "ix_server_name_active" in indexes_of(db, "server")

        _alembic("downgrade", "b3f1c0a9d2e4")
        assert "ix_user_username_active" not in indexes_of(db, "user")
        assert "ix_user_username" in indexes_of(db, "user"), "the global index is restored"
        assert "ix_server_name_active" not in indexes_of(db, "server")

        _alembic("upgrade", "head")
        assert "ix_user_username_active" in indexes_of(db, "user")
        assert _gaps(db) == {}


def test_a_table_dropped_by_hand_is_left_alone_by_a_downgrade(tmp_path, capsys):
    """A missing table is not the downgrade's business either — it reports it and continues."""
    with isolated_database(tmp_path) as db:
        _alembic("upgrade", "head")
        with sync_engine(db) as engine:
            drop_table(engine, "accountedit")
        capsys.readouterr()

        _alembic("downgrade", "a9c4e6b2d8f3")
        assert any("accountedit" in line for line in _skips(capsys.readouterr().out))
        assert revision_of(db) == "a9c4e6b2d8f3"


# --------------------------------------------------------------------------- the convention itself
def test_no_revision_applies_an_unguarded_schema_change():
    """Every revision states its change through #257's helpers, so none can collide with reality.

    Asserted over the revision files rather than through a run because it is a standing rule: the
    next release's revision has to use the helpers too, and an unguarded `create_table` reintroduces
    the unrecoverable state by itself.
    """
    unguarded = (
        "op.create_table(", "op.drop_table(", "op.create_index(", "op.drop_index(",
        "op.add_column(", "op.drop_column(", "batch_op.",
        "CREATE UNIQUE INDEX", "CREATE INDEX", "DROP INDEX",
    )
    for path in VERSIONS_DIR.glob("*.py"):
        source = path.read_text()
        for call in unguarded:
            assert call not in source, f"{path.name} still calls {call}"
        if "def upgrade" in source:
            assert "schema_migrations import" in source, f"{path.name} imports no helper"


def test_the_convention_is_documented_for_the_next_revision():
    """`docs/development.md` is where a contributor learns the rule; a module docstring is not enough."""
    development = (ALEMBIC_DIR.parents[2] / "docs" / "development.md").read_text()
    for promise in ("schema_migrations", "create_table_if_missing", "add_column_if_missing",
                    "upgrade head", "#257"):
        assert promise in development, promise
