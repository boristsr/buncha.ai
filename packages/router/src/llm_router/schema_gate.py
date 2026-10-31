"""Startup schema gate: the app never forward-fills a schema it did not create (#257).

Before this module, startup ran `SQLModel.metadata.create_all` unconditionally. That is idempotent
and harmless on an empty database, and harmless on a fully migrated one — but on a database that a
*newer build* had already partly brought forward it produced a state nothing could recover: the
release's new **tables** appeared while its new **columns** did not, because `create_all` never
alters an existing table, and `alembic_version` stayed where the old release had left it. The
router then booted clean and failed later, per request, with `no such column` (ticket comment 7198:
the dev router's dashboard 500ed on every signed-in page), and `alembic upgrade head` could not fix
it because the table-creating revisions in that span died with `table sessionepoch already exists`.

So startup now decides, from what is actually in the database, which of four states it is in:

* **empty** — create the schema and stamp it at the revision this code expects;
* **complete but unstamped** — today's documented bootstrap trap (§6): stamp it and say so, rather
  than replaying the baseline and dying;
* **behind** — refuse to boot, naming the revision in the database, the revision the code needs, and
  the command to run;
* **missing a table or a column** — refuse the same way, naming them. This is the forward-filled
  state above, and it is refused even when nothing else looks wrong.

Refusing is the point. A router that serves a schema behind its code looks healthy on the dashboard
and 500s on the first read of a newer column, which an operator reads as a permissions bug (the
analytics routes that break are the ones whose non-admin query names the new column, #106's pass).
Booting is not a safe default here: the failure is certain, delayed, and misreported.

The revision the code expects is read from the revision files rather than a constant, so it cannot
drift from the chain. When the revision directory is absent — an install that ships only the
package, where the entrypoint's migration step is not available either — the revision checks are
skipped and the column check still runs: a missing column is a certain failure on any install.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlmodel import SQLModel

from .logging_config import get_logger

ALEMBIC_DIR = Path(__file__).resolve().parents[2] / "alembic"
# Every documented deployment migrates with this (§6's container step, §9's bare-metal restart
# order), so the refusal names it verbatim rather than describing the step in prose.
MIGRATION_COMMAND = "uv run alembic -c packages/router/alembic.ini upgrade head"

_VERSION_TABLE = "alembic_version"
# Stands in for a table that is absent entirely, so one message covers missing tables and missing
# columns instead of two shapes an operator has to read separately.
MISSING_TABLE = "<table>"


class SchemaSkewError(RuntimeError):
    """The database cannot serve this build. The message is the operator's instruction."""


def head_revision() -> str | None:
    """The revision this build's revision chain ends at, or None when it cannot be read.

    Read off the revision files: a constant would be a second place to keep the head, and the one
    that drifts silently. `None` means "no chain visible here", which skips the revision compares
    while leaving the column compare in force.
    """
    if not (ALEMBIC_DIR / "versions").is_dir():
        return None
    heads = ScriptDirectory(str(ALEMBIC_DIR)).get_heads()
    if len(heads) != 1:
        # `upgrade head` refuses to pick a branch for the same reason, so saying it at boot is the
        # only way an operator learns it without running alembic themselves.
        raise SchemaSkewError(
            f"the revision chain has {len(heads)} heads ({', '.join(heads)}); "
            "one linear chain is required — merge or revert the revisions before starting"
        )
    return str(heads[0])


def revision_names() -> set[str] | None:
    """Every revision id this build knows, so a database stamped with an unknown one reads honestly."""
    if not (ALEMBIC_DIR / "versions").is_dir():
        return None
    return {script.revision for script in ScriptDirectory(str(ALEMBIC_DIR)).walk_revisions()}


def current_revision(conn: Any) -> str | None:
    """The revision stamped inside the database file, or None when it carries none."""
    if _VERSION_TABLE not in [name.lower() for name in inspect(conn).get_table_names()]:
        return None
    rows = conn.execute(text(f"SELECT version_num FROM {_VERSION_TABLE}")).scalars().all()
    if not rows:
        return None
    if len(rows) > 1:
        raise SchemaSkewError(
            f"{_VERSION_TABLE} holds {len(rows)} revisions ({', '.join(map(str, rows))}); "
            f"one revision is required — run `{MIGRATION_COMMAND}` after checking the chain"
        )
    return str(rows[0])


def stamp_head(conn: Any) -> str | None:
    """Write the revision row without running migrations — the same row `alembic stamp head` writes.

    Done by hand rather than through alembic's command API because startup has no alembic
    configuration object: this is the whole of what stamping does, one table and one row, and alembic
    reads it back unchanged.
    """
    head = head_revision()
    if head is None:
        return None
    if _VERSION_TABLE not in [name.lower() for name in inspect(conn).get_table_names()]:
        conn.execute(text(
            f"CREATE TABLE {_VERSION_TABLE} ("
            "version_num VARCHAR(32) NOT NULL, "
            f"CONSTRAINT {_VERSION_TABLE}_pkc PRIMARY KEY (version_num))"
        ))
    conn.execute(text(f"DELETE FROM {_VERSION_TABLE}"))
    conn.execute(text(f"INSERT INTO {_VERSION_TABLE} (version_num) VALUES (:rev)"), {"rev": head})
    return head


def schema_gaps(conn: Any) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """What the schema is missing, and what it carries that this build's models do not describe.

    Compared case-insensitively: SQLite matches table names without regard to case and Postgres
    folds them to lower case, so an exact-case compare would invent a refusal on a fine database.
    """
    inspector = inspect(conn)
    tables = {name.lower(): name for name in inspector.get_table_names()}
    missing: dict[str, list[str]] = {}
    extra: dict[str, list[str]] = {}
    for name, table in SQLModel.metadata.tables.items():
        stored = tables.get(name.lower())
        if stored is None:
            missing[name] = [MISSING_TABLE]
            continue
        wanted = {column.name.lower() for column in table.columns}
        present = {column["name"].lower() for column in inspector.get_columns(stored)}
        gap = sorted(column.name for column in table.columns if column.name.lower() not in present)
        if gap:
            missing[name] = gap
        surplus = sorted(column["name"] for column in inspector.get_columns(stored)
                         if column["name"].lower() not in wanted)
        if surplus:
            extra[name] = surplus
    return missing, extra


def database_url() -> str:
    """The database the refusal should name, read lazily from the app's settings."""
    # Deferred import: this module is imported by the lifespan, and `config.get_settings` caches —
    # importing it at module scope would tie the revision-file reads to the settings cache.
    from .config import get_settings

    return get_settings().database_url


def gap_message(current: str | None, head: str | None, missing: dict[str, list[str]],
                *, url: str | None = None) -> str:
    """A missing table or column, with the fix in the same sentence (#257).

    Public because the restore preflight (#287) reports this same state about a backup file, and two
    wordings for one problem is the drift this module exists to prevent. `url` defaults to the live
    database, which is the file the operator has to run the command against; the preflight passes the
    live URL too, because by the time the command runs the restored file *is* the live one.
    """
    gap = "; ".join(
        f"{table}: {', '.join(columns) if columns != [MISSING_TABLE] else 'the table itself'}"
        for table, columns in missing.items()
    )
    where = f"at revision {current}" if current else "with no revision stamped"
    return (
        f"the database is {where} and this build needs "
        f"{head or 'a schema its revisions describe'}: missing {gap}. "
        f"Run `{MIGRATION_COMMAND}` against {url or database_url()} before starting — an upgrade now "
        "tolerates tables and columns that already exist (#257), so it repairs this state instead "
        "of dying on the first one."
    )


def behind_message(current: str, head: str, *, url: str | None = None) -> str:
    """The refusal for a schema behind its build, in one place so the gate and the preflight agree.

    The message is an instruction, not a diagnosis: revision found, revision needed, the exact command, and
    the file to run it against — because the operator is mid-restore and the next thing they do is type it.
    """
    return (
        f"the database is at Alembic revision {current} and this build needs {head}. "
        f"Run `{MIGRATION_COMMAND}` against {url or database_url()} before starting; "
        "starting anyway would serve pages that fail on the first query naming a newer column."
    )


def ensure_schema(conn: Any) -> None:
    """Create the schema when the database is empty; otherwise verify it and refuse if unusable.

    Runs inside `engine.begin()`, so the schema creation and the stamp land in one transaction.
    """
    log = get_logger("schema")
    head = head_revision()
    if not inspect(conn).get_table_names():
        SQLModel.metadata.create_all(conn)
        stamped = stamp_head(conn)
        log.info("schema_created", tables=len(SQLModel.metadata.tables), revision=stamped)
        return

    current = current_revision(conn)
    missing, extra = schema_gaps(conn)

    if missing:
        log.error(
            "schema_skew",
            current=current,
            expected=head,
            missing=dict(missing),
            command=MIGRATION_COMMAND,
        )
        raise SchemaSkewError(gap_message(current, head, missing))

    if extra:
        # More columns than the models describe means a database from a newer build, or one edited by
        # hand. Nothing the app reads is absent, so this is reported and served — the migration
        # chain's downgrade path is the way back (§6).
        log.warning("schema_ahead_of_code", current=current, extra=dict(extra))

    if current is None:
        stamped = stamp_head(conn)
        log.warning(
            "schema_unstamped",
            revision=stamped,
            reason="every table and column this build needs is present, so the schema is complete "
                   "but the database carries no alembic_version; stamped rather than replayed (§6)",
        )
        return

    known_revisions = revision_names()
    if head is not None and current != head:
        if known_revisions is not None and current not in known_revisions:
            raise SchemaSkewError(
                f"the database is stamped at revision {current}, which this build's revision chain "
                f"does not contain; the database comes from a newer build — upgrade the build, or "
                f"downgrade the database with `alembic -c packages/router/alembic.ini downgrade {head}`"
            )
        log.error(
            "schema_behind",
            current=current,
            expected=head,
            command=MIGRATION_COMMAND,
            reason="a schema behind this build looks healthy and fails on the first read of a newer "
                   "column (#257); booting anyway is the failure mode this gate exists to prevent",
        )
        raise SchemaSkewError(behind_message(current, head))

    # Revision at head and nothing missing: the normal boot.
    log.debug("schema_current", revision=current)
