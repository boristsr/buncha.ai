"""#257: startup refuses a schema behind the code instead of half-applying a release.

The state this ticket reports is a database stamped at an old revision whose *tables* were already
brought forward by the app's unconditional `create_all` while its *columns* were not — because
`create_all` never alters an existing table. That router boots clean and then 500s on the first read
of a newer column (comment 7198's dashboard outage, and #106's note that the analytics routes which
break are the non-admin shapes, so it reads as a permissions bug), and `alembic upgrade head` could
not repair it.

Each test below builds one of the four states the gate distinguishes in its own database file,
because the whole point is that the state of the file decides what startup does.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from db_states import (
    LEGACY_LEDGER_COLUMNS,
    OLD_REVISION,
    VERSIONS_DIR,
    drop_table,
    forward_fill,
    full_schema,
    isolated_database,
    revision_of,
    stamp,
    sync_engine,
)
from llm_router import schema_gate
from llm_router.main import app
from llm_router.schema_gate import MISSING_TABLE, SchemaSkewError, stamp_head

REPO = Path(__file__).resolve().parents[1]


def _console(capfd, event: str) -> list[str]:
    """The startup lines as an operator sees them, at file-descriptor level.

    `capture_logs()` cannot see them: the lifespan calls `configure_logging()` before the schema gate
    runs, and that replaces the processor chain the capture had installed — the same ordering trap
    #244's guard logger documents. The console is also the surface that matters, because these lines
    are written before the app can serve anything.
    """
    return [line for line in capfd.readouterr().out.splitlines() if f'"event": "{event}"' in line]


# --------------------------------------------------------------------------- the revision the code wants
def test_the_gate_reads_its_revision_from_the_chain_not_from_a_constant():
    """Head is derived from the revision files, so it cannot drift from the migration chain."""
    revisions = {}
    for path in VERSIONS_DIR.glob("*.py"):
        source = path.read_text()
        revision = re.search(r"^revision(?:: str)? = ['\"](.+?)['\"]", source, re.M)
        down = re.search(r"^down_revision(?:: [^=]+)? = ['\"](.+?)['\"]", source, re.M)
        assert revision is not None, f"{path.name} declares no revision"
        revisions[revision.group(1)] = down.group(1) if down else None
    heads = [rev for rev in revisions if rev not in revisions.values()]

    assert len(heads) == 1, f"the chain must be single-headed, got {heads}"
    assert schema_gate.head_revision() == heads[0]
    assert OLD_REVISION in revisions, "the test's 'behind' revision is not on the chain"
    assert schema_gate.revision_names() == set(revisions)


def test_the_lifespan_no_longer_creates_the_schema_unconditionally():
    """`create_all` in the lifespan is the bug this ticket is about, so it must not come back.

    A gate that compares and then still forward-fills would half-apply a release exactly as before;
    the only `create_all` startup may run is the one behind the empty-database branch.
    """
    lifespan_source = (REPO / "packages" / "router" / "src" / "llm_router" / "main.py").read_text()
    assert "metadata.create_all" not in lifespan_source, "the lifespan forward-fills again"
    assert "ensure_schema" in lifespan_source
    gate_source = (REPO / "packages" / "router" / "src" / "llm_router" / "schema_gate.py").read_text()
    assert "SQLModel.metadata.create_all" in gate_source, "nothing creates an empty database"


# --------------------------------------------------------------------------- empty database
def test_an_empty_database_is_created_and_stamped(tmp_path, capfd):
    """A first boot has nothing to compare against, so it builds the schema and stamps head."""
    with isolated_database(tmp_path) as db:
        assert not db.exists()
        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200
        assert _console(capfd, "schema_created"), "an empty database must be created"
        assert not _console(capfd, "schema_skew")
        assert not _console(capfd, "schema_unstamped")

    assert db.exists()
    with sync_engine(db) as engine, engine.connect() as conn:
        assert "requestlog" in sa.inspect(conn).get_table_names()
        assert {column["name"] for column in sa.inspect(conn).get_columns("requestlog")}
    assert revision_of(db) == schema_gate.head_revision()


def test_a_second_boot_of_a_migrated_database_says_nothing(tmp_path, capfd):
    """The normal case, and the baseline for the three states below: silent, and it serves."""
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            stamp(engine, schema_gate.head_revision())
        with TestClient(app) as first:
            assert first.get("/healthz").status_code == 200
        capfd.readouterr()  # the first boot's startup lines are the baseline, not this test's claim

        with TestClient(app) as second:
            assert second.get("/healthz").status_code == 200

        assert revision_of(db) == schema_gate.head_revision()
        for event in ("schema_skew", "schema_behind", "schema_unstamped", "schema_ahead_of_code"):
            assert not _console(capfd, event), event


# --------------------------------------------------------------------------- complete but unstamped (§6's trap)
def test_a_complete_unstamped_database_is_stamped_and_says_so(tmp_path, capfd):
    """The bootstrap trap: every table, no `alembic_version`. Repaired now, not replayed.

    Before #257 this database died on the next migration-enabled boot, when the baseline's
    `create_table` collided with the tables `create_all` had made. Stamping it at startup is the
    same repair §6 told operators to run by hand.
    """
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            stamp(engine, None)
        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200

        assert revision_of(db) == schema_gate.head_revision(), "the repair did not land"
        stamped = _console(capfd, "schema_unstamped")
        assert len(stamped) == 1, "the boot has to say what it did to the operator's database"
        assert schema_gate.head_revision() in stamped[0]
        assert "complete" in stamped[0]

        # Once repaired it stays repaired: the next boot has nothing to warn about.
        with TestClient(app) as second:
            assert second.get("/healthz").status_code == 200
        assert not _console(capfd, "schema_unstamped")


# --------------------------------------------------------------------------- behind head
def test_a_database_behind_head_refuses_and_names_both_revisions(tmp_path, capfd):
    """The refusal the maintainer asked for: current revision, needed revision, and the command."""
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            stamp(engine, OLD_REVISION)
        with pytest.raises(SchemaSkewError) as raised:
            with TestClient(app):
                pass  # unreachable: startup raises before any request is served

        message = str(raised.value)
        head = schema_gate.head_revision()
        assert OLD_REVISION in message and head in message
        assert "upgrade head" in message and "alembic.ini" in message
        assert str(db) in message, "an operator has to know which database to migrate"
        assert revision_of(db) == OLD_REVISION, "a refusal must not migrate anything itself"

        behind = _console(capfd, "schema_behind")
        assert len(behind) == 1, "the structured line is what an operator greps for"
        assert OLD_REVISION in behind[0] and head in behind[0]
        assert "upgrade head" in behind[0]


def test_a_database_stamped_with_an_unknown_revision_says_it_is_from_a_newer_build(tmp_path):
    """An id this chain does not contain is not "behind" — telling the operator to upgrade would be wrong."""
    unknown = "zz112233aabb"
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            stamp(engine, unknown)
        with pytest.raises(SchemaSkewError) as raised:
            with TestClient(app):
                pass

        assert unknown in str(raised.value)
        assert "newer build" in str(raised.value)
        assert "upgrade head" not in str(raised.value), "upgrading cannot resolve a revision it does not know"


# --------------------------------------------------------------------------- the reported failure
def test_the_forward_filled_database_is_refused_by_column(tmp_path, capfd):
    """Comment 7198's state, refused before it can serve a single page.

    Stamped at an old revision, the release's newer **tables** present, its new **columns** absent.
    The three columns are the ones the dev router was missing, and the dashboard's request-log query
    names them all — which is why the outage looked like a broken page rather than a bad schema.
    """
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            forward_fill(engine, "requestlog", LEGACY_LEDGER_COLUMNS)
            stamp(engine, OLD_REVISION)
        with pytest.raises(SchemaSkewError) as raised:
            with TestClient(app):
                pass

        message = str(raised.value)
        assert "requestlog" in message
        for column in LEGACY_LEDGER_COLUMNS:
            assert column in message, f"the refusal must name {column}"
        assert "upgrade head" in message

        skew = _console(capfd, "schema_skew")
        assert len(skew) == 1
        for column in LEGACY_LEDGER_COLUMNS:
            assert column in skew[0]

        # And the refusal is not a migration: nothing was added, and nothing was stamped forward.
        with sync_engine(db) as engine, engine.connect() as conn:
            present = {column["name"] for column in sa.inspect(conn).get_columns("requestlog")}
            assert present.isdisjoint(LEGACY_LEDGER_COLUMNS)
        assert revision_of(db) == OLD_REVISION


def test_a_missing_table_is_named_as_the_table(tmp_path):
    """`create_all` does create missing tables, so this state cannot arise from it — a hand-edited or
    partially deleted database is the only way to get here, and the message has to say so plainly."""
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            stamp(engine, schema_gate.head_revision())
            drop_table(engine, "accountedit")
        with pytest.raises(SchemaSkewError) as raised:
            with TestClient(app):
                pass

        message = str(raised.value)
        assert "accountedit" in message and "the table itself" in message
        assert OLD_REVISION not in message, "the revision is at head here, so blaming it misleads"


def test_more_columns_than_the_models_describe_is_warned_and_served(tmp_path, capfd):
    """A database ahead of the code still answers every query the app makes, so it is reported, not refused.

    Refusing here would take a router down over a column it never reads; the way back is alembic's
    downgrade path, which §6 already documents.
    """
    with isolated_database(tmp_path) as db:
        with sync_engine(db) as engine:
            full_schema(engine)
            stamp(engine, schema_gate.head_revision())
            with engine.begin() as conn:
                conn.execute(sa.text("ALTER TABLE requestlog ADD COLUMN from_a_newer_build TEXT"))
        with TestClient(app) as client:
            assert client.get("/healthz").status_code == 200
        ahead = _console(capfd, "schema_ahead_of_code")
        assert len(ahead) == 1 and "from_a_newer_build" in ahead[0]
        assert not _console(capfd, "schema_skew")


# --------------------------------------------------------------------------- the gate's own reads
def test_a_revision_row_holding_two_revisions_is_refused(tmp_path):
    """Alembic would refuse to pick one too, so startup must not pretend one of them is the state."""
    db = tmp_path / "two.db"
    with sync_engine(db) as engine:
        full_schema(engine)
        stamp(engine, OLD_REVISION)
        with engine.begin() as conn:
            conn.execute(sa.text("INSERT INTO alembic_version (version_num) VALUES ('zz-other')"))
        with engine.connect() as conn:
            with pytest.raises(SchemaSkewError) as raised:
                schema_gate.current_revision(conn)
        assert "2 revisions" in str(raised.value)


def test_an_empty_database_is_behind_on_every_table(tmp_path):
    """A file with nothing in it is, technically, missing every table — which is why the gate tests
    for an empty database *before* comparing, and creates it rather than refusing (its first state)."""
    with sync_engine(tmp_path / "nothing.db") as engine, engine.connect() as conn:
        assert schema_gate.current_revision(conn) is None
        missing, extra = schema_gate.schema_gaps(conn)
        assert set(missing) == set(SQLModel.metadata.tables)
        assert all(columns == [MISSING_TABLE] for columns in missing.values())
        assert extra == {}


def test_stamp_head_is_idempotent_and_leaves_one_row(tmp_path):
    db = tmp_path / "stamp.db"
    with sync_engine(db) as engine:
        full_schema(engine)
        with engine.begin() as conn:
            assert stamp_head(conn) == schema_gate.head_revision()
        with engine.begin() as conn:
            assert schema_gate.current_revision(conn) == schema_gate.head_revision()
            assert stamp_head(conn) == schema_gate.head_revision()
        with engine.connect() as conn:
            rows = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all()
        assert rows == [schema_gate.head_revision()]


def test_the_gate_needs_no_alembic_directory_to_notice_a_missing_column(tmp_path, monkeypatch):
    """An install that ships only the package has no revision files to compare against, and the
    column check still holds — a missing column fails on any install."""
    monkeypatch.setattr(schema_gate, "ALEMBIC_DIR", tmp_path / "absent")
    assert schema_gate.head_revision() is None

    db = tmp_path / "packageonly.db"
    with sync_engine(db) as engine:
        full_schema(engine)
        forward_fill(engine, "requestlog", ("gap_reason",))
        with engine.connect() as conn:
            missing, _extra = schema_gate.schema_gaps(conn)
            assert missing == {"requestlog": ["gap_reason"]}


# --------------------------------------------------------------------------- what the docs promise
def test_the_startup_gate_is_documented_for_contributors():
    """`docs/development.md` told contributors that startup runs `create_all`; that sentence is the
    behaviour this commit replaces, so it has to describe the gate instead (#109's doc-currency rule)."""
    development = (REPO / "docs" / "development.md").read_text()
    assert "schema_gate.ensure_schema" in development
    assert "refuses to boot" in development
    assert "`create_all` no longer runs against an existing database" in development
    assert "stamped at the chain head" in development, "the test world's shape is documented too"


def test_the_refusal_and_its_fix_are_documented():
    """§6 and §9 are what an operator reads during the outage, so they have to describe the gate.

    Part 3's claim is these two sections: the refusal with its command, the three cases the message
    distinguishes, and the restart order that was already right. The live failure that produced this
    ticket stays quoted, because it is the sentence an operator searches for.
    """
    deployment = (REPO / "docs" / "deployment.md").read_text()
    assert "A database behind the code refuses to boot" in deployment
    assert "refuses to boot" in deployment
    assert "#257 skipped" in deployment, "the line an operator greps a migration's output for"
    assert "schema_ahead_of_code" in deployment, "a schema ahead of the code is a different answer"
    assert "uv run alembic -c packages/router/alembic.ini upgrade head" in deployment
    assert "does not run migrations" in deployment
    assert "no such column: server.allow_nested_router" in deployment


def test_the_bootstrap_trap_is_documented_as_repaired_not_replayed():
    """§6 tells operators how an unstamped database gets well. Once the gate stamps it at boot, the
    prose has to describe the boot rather than a manual `stamp head` (#109's doc-currency rule)."""
    deployment = (REPO / "docs" / "deployment.md").read_text()
    assert "Bootstrap trap" in deployment
    assert "no `alembic_version`" in deployment
    assert "create_all" in deployment


def test_the_entrypoint_describes_the_gate_and_not_the_removed_create_all():
    """`docker-entrypoint.sh` is the one place that explains the container's boot order to someone
    reading the image, and it still said startup runs an idempotent `create_all` (#300). #257 replaced
    that with the gate, whose point is that it *refuses* rather than repairs, so the migration step
    below stays required for a different reason than the comment gave. Comment text only: the guard
    asserts the sentence, not the shell, and the shell's `set -e`, its env guard and `exec "$@"` are
    checked here so a rewrite of the prose cannot quietly change the boot.
    """
    entrypoint = (REPO / "docker-entrypoint.sh").read_text()
    assert "create_all" not in entrypoint, "nothing forward-fills the schema at startup any more (#257)"
    assert "schema_gate.ensure_schema" in entrypoint
    assert "refuses to boot" in entrypoint, "the reason the migration step is still required"
    assert "docs/deployment.md" in entrypoint, "§6 is where the refusal and its fix are written up"
    assert "§9" not in entrypoint, "§9 is bare metal; migrations are §6"
    assert "LLM_ROUTER_RUN_MIGRATIONS" in entrypoint
    assert "upgrade head" in entrypoint
    assert entrypoint.startswith("#!/bin/sh")
    assert "\nset -e\n" in entrypoint
    assert 'exec "$@"' in entrypoint
