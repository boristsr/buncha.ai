"""Shared builder for the database states #257 is about, used by two test modules.

`test_schema_gate.py` needs these to make a file the startup gate refuses; `test_migration_recovery.py`
needs them to make a file `alembic upgrade head` has to repair. Both are building the *same* shapes —
the ticket's failure is one state seen from two sides — so the builders live here rather than twice.

The states are made by hand rather than by running an old release: dropping columns from a complete
schema produces exactly the database `create_all` left behind (its tables, not its columns) without
needing the models of a build that no longer exists.
"""
from __future__ import annotations

import asyncio
import os
from contextlib import contextmanager
from pathlib import Path

import sqlalchemy as sa
from sqlmodel import SQLModel

from llm_router import models, schema_gate  # noqa: F401  (models registers every table on SQLModel.metadata)
from llm_router.bootstrap import bootstrap_admin
from llm_router.config import get_settings
from llm_router.db import dispose_engine, get_engine
from llm_router.schema_gate import stamp_head

REPO = Path(__file__).resolve().parents[1]
ALEMBIC_DIR = REPO / "packages" / "router" / "alembic"
VERSIONS_DIR = ALEMBIC_DIR / "versions"

# A revision several releases behind head, which is what the dev router in comment 7198 was sitting
# at. The id only has to be one the chain actually contains, so that "behind" is a real comparison
# rather than an invented string.
OLD_REVISION = "e6a2b9d4c7f1"
# The three columns the dev database lacked: #208's `auth_source`, #211's `warm_gate_ms`, #234's
# `gap_reason`. Named here because the reported failure is exactly a read that names them.
LEGACY_LEDGER_COLUMNS = ("auth_source", "warm_gate_ms", "gap_reason")


@contextmanager
def sync_engine(path: Path):
    """A sync engine over the app's file: building a state must not need the app's async engine."""
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        yield engine
    finally:
        engine.dispose()


def full_schema(engine: sa.engine.Engine) -> None:
    """The schema this build's models describe — what `create_all` produces."""
    SQLModel.metadata.create_all(engine)


def stamp(engine: sa.engine.Engine, revision: str | None) -> None:
    """Write (or clear) the revision row, the way `alembic stamp` does.

    Stamping `None` leaves the tables with no `alembic_version` at all — the bootstrap trap §6
    documents and the state the dev router fell into by running with `LLM_ROUTER_RUN_MIGRATIONS=0`.
    """
    with engine.begin() as conn:
        names = [name.lower() for name in sa.inspect(conn).get_table_names()]
        if "alembic_version" in names:
            conn.execute(sa.text("DELETE FROM alembic_version"))
        if revision is not None:
            if "alembic_version" not in names:
                conn.execute(sa.text(
                    "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL, "
                    "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
                ))
            conn.execute(sa.text("INSERT INTO alembic_version (version_num) VALUES (:rev)"),
                         {"rev": revision})


def forward_fill(engine: sa.engine.Engine, table: str, columns: tuple[str, ...]) -> None:
    """Drop columns from a fully built schema: the release applied as "tables yes, columns no".

    The real path is `create_all` declining to alter an existing table; dropping the columns from a
    complete schema produces the same database by a route that does not need the old models.
    """
    with engine.begin() as conn:
        for column in columns:
            conn.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN {column}"))


def drop_table(engine: sa.engine.Engine, table: str) -> None:
    with engine.begin() as conn:
        conn.execute(sa.text(f"DROP TABLE {table}"))


def revision_of(path: Path) -> str | None:
    """The revision stamped in a database file, read without the app's engine."""
    with sync_engine(path) as engine, engine.connect() as conn:
        if "alembic_version" not in [n.lower() for n in sa.inspect(conn).get_table_names()]:
            return None
        row = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
        return None if row is None else str(row)


def tables_of(path: Path) -> set[str]:
    """Every table in the file, lower-cased — `base` should leave only Alembic's own row."""
    if not path.exists():
        return set()
    with sync_engine(path) as engine, engine.connect() as conn:
        return {name.lower() for name in sa.inspect(conn).get_table_names()}


def columns_of(path: Path, table: str) -> set[str]:
    with sync_engine(path) as engine, engine.connect() as conn:
        return {column["name"] for column in sa.inspect(conn).get_columns(table)}


def indexes_of(path: Path, table: str) -> set[str]:
    """Index names, including the partial unique indexes #142's pattern builds with raw SQL."""
    with sync_engine(path) as engine, engine.connect() as conn:
        return {index["name"] for index in sa.inspect(conn).get_indexes(table)}


@contextmanager
def isolated_database(tmp_path: Path):
    """Point the app at this directory and yield the database file it will actually open.

    `Settings.database_url` is always `<data_dir>/llm_router.db`, so a test cannot name its own file
    — it builds the state at the path this yields. The app reads the directory through the cached
    `Settings`, so the cache and the engine are both replaced here and both restored afterwards, the
    same isolation #3's bootstrap test uses. The shared schema is rebuilt on the way out because the
    gate may have refused, or a migration may have moved the isolated file to `base`, before the app
    ever created anything.
    """
    prev_data_dir = os.environ["LLM_ROUTER_DATA_DIR"]
    os.environ["LLM_ROUTER_DATA_DIR"] = str(tmp_path)
    get_settings.cache_clear()
    asyncio.run(dispose_engine())
    try:
        yield tmp_path / "llm_router.db"
    finally:
        async def _restore() -> None:
            # Dispose while the environment still names the isolated directory, then rebuild the
            # shared world the rest of the module (and every later module) expects.
            await dispose_engine()
            os.environ["LLM_ROUTER_DATA_DIR"] = prev_data_dir
            get_settings.cache_clear()
            engine = get_engine()
            async with engine.begin() as conn:
                await conn.run_sync(SQLModel.metadata.create_all)
                await conn.run_sync(stamp_head)
            await bootstrap_admin()

        asyncio.run(_restore())
