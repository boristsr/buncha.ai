"""Alembic revision helpers: apply only what is actually missing (#257, part 2).

A revision used to assume it was running against exactly the schema its predecessor left. That is
true for a database that only ever went through Alembic, and false for every other one. The app's
`create_all` — before #257 part 1 stopped it running on an existing schema — created a release's new
**tables** without its new **columns**, because `create_all` never alters a table that exists. The
next `alembic upgrade head` then died on the first `create_table` with `table sessionepoch already
exists`, so the columns behind it were never added and the skew became unrecoverable: the state this
ticket is about. A hand-edited database, or one downgraded from a newer build, collides the same way
in the other direction.

Every revision therefore states its intent through the helpers below instead of calling Alembic's
`op.create_table`, `op.create_index`, `batch_op.add_column` and their drop counterparts. Each helper
looks at the live schema and does nothing when the object is already there, which means:

* `upgrade head` over a forward-filled database adds the columns it is missing and skips the tables,
  indexes and constraints that already exist — so it repairs the state instead of aborting on it;
* `downgrade` against a schema that does not hold the object it would remove leaves that object
  alone rather than raising.

Skipping is not "already migrated". A revision whose table exists but whose columns do not still
runs and still adds them: the guards are per object, which is exactly how a half-applied release
gets into this state.

Every skip is printed, because silence here is the trap: an upgrade that "succeeded" while quietly
doing nothing is indistinguishable from one that fixed the schema.

`docs/development.md` states this as the convention for new revisions.
"""
from __future__ import annotations

import sys
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from alembic.util import messaging

# Prefix on every skip line so an operator can grep a migration's output for what was not applied.
SKIP_PREFIX = "#257 skipped"


# --------------------------------------------------------------------------- what the schema holds
def _inspector() -> Any:
    """The schema as it stands mid-migration, on the connection Alembic is using.

    `sqlalchemy.inspect` is untyped in its stubs, so the return is spelled `Any` rather than
    `sa.Inspection`, which the package does not re-export.
    """
    return sa.inspect(op.get_bind())


def _tables() -> dict[str, str]:
    return {name.lower(): name for name in _inspector().get_table_names()}


def table_exists(name: str) -> bool:
    # Case-insensitive: SQLite matches table names without regard to case and Postgres folds them to
    # lower case, so an exact-case compare would re-run a create over a table that is there.
    return name.lower() in _tables()


def column_exists(table: str, column: str) -> bool:
    stored = _tables().get(table.lower())
    if stored is None:
        return False
    return column.lower() in {c["name"].lower() for c in _inspector().get_columns(stored)}


def _stored_ddl(name: str, type_: str) -> str:
    """The DDL SQLite stored for an object of this catalog type; "" off SQLite and when absent.

    `sqlite_master` is SQLite's single catalog — it holds tables, indexes, triggers and views under a
    `type` column — and it is the only place SQLite records a constraint's name: the inspector's
    `get_unique_constraints`/`get_foreign_keys` return them unnamed, since SQLite has no
    constraint-name column. Non-SQLite dialects get "", and callers treat that as "cannot say".
    """
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return ""
    rows = bind.execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type = :type AND LOWER(name) = LOWER(:name)"),
        {"type": type_, "name": name},
    ).fetchall()
    return " ".join(str(row[0] or "") for row in rows)


def _named_in_ddl(table: str, name: str) -> bool | None:
    """Whether a constraint name is present, where only the stored DDL can tell.

    None means the dialect cannot say — and callers then run the operation rather than skip it,
    because a duplicated constraint is refused by the database instead of silently doubled.
    """
    if op.get_bind().dialect.name != "sqlite":
        return None
    if not table_exists(table):
        return False
    return name.lower() in _stored_ddl(table, "table").lower()


def index_exists(table: str, index: str) -> bool:
    stored = _tables().get(table.lower())
    if stored is None:
        return False
    inspector = _inspector()
    names = {i["name"].lower() for i in inspector.get_indexes(stored)}
    # A unique constraint is stored as an index by SQLite, and the naming convention puts both under
    # the table's entry; unique constraints are checked too so a named one counts.
    names |= {c["name"].lower() for c in inspector.get_unique_constraints(stored) if c.get("name")}
    # Partial indexes are the shape #257's chain creates with raw SQL, and SQLite keeps them in
    # sqlite_master by name; reading that text as well covers what the inspector's parse misses.
    return index.lower() in names or bool(_stored_ddl(index, "index"))


def constraint_exists(table: str, name: str) -> bool:
    stored = _tables().get(table.lower())
    if stored is None:
        return False
    inspector = _inspector()
    names = {c["name"].lower() for c in inspector.get_unique_constraints(stored) if c.get("name")}
    names |= {i["name"].lower() for i in inspector.get_indexes(stored)}
    # A table-level UNIQUE is named only in SQLite's stored DDL, so the inspector is not the last word.
    return name.lower() in names or _named_in_ddl(stored, name) is True


def foreign_key_exists(table: str, name: str) -> bool:
    # Foreign keys are the exception the inspector cannot name on any dialect — it returns their
    # columns, not their constraint name — so SQLite's stored DDL is the only place to look. Where
    # it cannot answer, the caller runs the create: a duplicate FK is refused by the database rather
    # than silently doubled.
    return _named_in_ddl(table, name) is True


def foreign_key_known_absent(table: str, name: str) -> bool:
    """True only when SQLite's stored DDL says the named FK is not there."""
    return _named_in_ddl(table, name) is False


# --------------------------------------------------------------------------- tables
def create_table_if_missing(name: str, *definitions: Any, **kwargs: Any) -> None:
    """Create a table only when the database does not already have it (#257's collision)."""
    if table_exists(name):
        _skip("create_table", name)
        return
    op.create_table(name, *definitions, **kwargs)


def drop_table_if_present(name: str) -> None:
    if not table_exists(name):
        _skip("drop_table", name)
        return
    op.drop_table(name)


# --------------------------------------------------------------------------- columns
def add_columns_if_missing(table: str, columns: Sequence[sa.Column]) -> None:
    """Add the columns this revision wants that the table does not have, in one batched ALTER.

    Batched because SQLite cannot add a column in place on every release path, which is why the
    revisions wrapped these in `batch_alter_table` before; the batching moves here so a revision
    reads as "these columns belong on this table". A table that is absent entirely is not this
    revision's business: creating it is what the revision's own `create_table_if_missing` does.
    """
    if not table_exists(table):
        _skip("add_column", f"{table} (table absent)", ", ".join(c.name for c in columns))
        return
    missing = [column for column in columns if not column_exists(table, column.name)]
    if not missing:
        _skip("add_column", table, ", ".join(column.name for column in columns))
        return
    with op.batch_alter_table(table) as batch_op:
        for column in missing:
            batch_op.add_column(column)


def add_column_if_missing(table: str, column: sa.Column) -> None:
    add_columns_if_missing(table, [column])


def drop_columns_if_present(table: str, names: Sequence[str]) -> None:
    if not table_exists(table):
        _skip("drop_column", f"{table} (table absent)", ", ".join(names))
        return
    present = [name for name in names if column_exists(table, name)]
    if not present:
        _skip("drop_column", table, ", ".join(names))
        return
    with op.batch_alter_table(table) as batch_op:
        for name in present:
            batch_op.drop_column(name)


def drop_column_if_present(table: str, name: str) -> None:
    drop_columns_if_present(table, [name])


# --------------------------------------------------------------------------- nullability
def set_column_nullable(
    table: str, column: str, *, existing_type: Any, nullable: bool
) -> None:
    """Flip one column's nullability, or leave the schema alone when it already says what this
    revision wants (#255).

    SQLite has no in-place ALTER for this, so it goes through the batched copy-recreate, which is
    why this lives beside the other guarded helpers rather than inline in a revision (#257's rule:
    a revision states intent, the helpers look at the live schema). The type must be stated
    because Alembic's batch alter carries it into the rebuilt table; inferring it from the live
    schema would let an unrelated type change ride along unnoticed. That same recreation reflects
    and rebuilds the table's own indexes, so a caller must not re-assert them afterwards: doing so
    reports a skip for an index the recreation just carried across, and #257's clean-run output
    reads those skip lines as an upgrade that quietly did nothing.

    A missing column or table is skipped the way the other helpers skip, naming what was not done
    — and a downgrade that flips back to NOT NULL is the caller's business to make safe, because
    only the caller knows which rows carry NULL by this revision's own design.
    """
    if not table_exists(table):
        _skip("alter_column", f"{table} (table absent)", column)
        return
    columns = {name.lower(): col for name, col in
               ((c["name"], c) for c in _inspector().get_columns(table))}
    current = columns.get(column.lower())
    if current is None:
        _skip("alter_column", f"{table}.{column} (column absent)")
        return
    if bool(current["nullable"]) == nullable:
        _skip("alter_column", f"{table}.{column}",
              "already " + ("nullable" if nullable else "NOT NULL"))
        return
    with op.batch_alter_table(table) as batch_op:
        batch_op.alter_column(column, existing_type=existing_type, nullable=nullable)


# --------------------------------------------------------------------------- indexes
def create_index_if_missing(
    index: str, table: str, columns: Sequence[str], *, unique: bool = False,
    partial_where: str | None = None,
) -> None:
    """Create an index unless the schema already carries it under this name.

    `partial_where` exists for the partial unique indexes #257's chain builds with raw SQL — the
    active-scoped uniqueness of #142's pattern — because Alembic cannot express a partial index
    through `op.create_index`. Stating the predicate here keeps the guard the same for them as for
    the rest of the chain.
    """
    if not table_exists(table):
        _skip("create_index", f"{table}.{index} (table absent)")
        return
    if index_exists(table, index):
        _skip("create_index", f"{table}.{index}")
        return
    if partial_where is not None:
        columns_sql = ", ".join(f'"{column}"' for column in columns)
        op.execute(
            f'CREATE {"UNIQUE " if unique else ""}INDEX "{index}" ON "{table}" '
            f"({columns_sql}) WHERE {partial_where}"
        )
        return
    op.create_index(index, table, list(columns), unique=unique)


def create_expression_index_if_missing(
    index: str, table: str, expression: str, *, unique: bool = False,
    partial_where: str | None = None,
) -> None:
    """Create an expression index unless the schema already carries it (#1015).

    SQLite expression indexes (e.g. `lower(username)`) cannot go through `create_index_if_missing`'s
    quoted-column list, so this is the same guarded raw-SQL path for one expression. `partial_where`
    is the active-row predicate, matching the existing partial unique indexes.
    """
    if not table_exists(table):
        _skip("create_index", f"{table}.{index} (table absent)")
        return
    if index_exists(table, index):
        _skip("create_index", f"{table}.{index}")
        return
    where = f" WHERE {partial_where}" if partial_where else ""
    op.execute(
        f'CREATE {"UNIQUE " if unique else ""}INDEX "{index}" ON "{table}" '
        f"({expression}){where}"
    )


def drop_index_if_present(index: str, table: str) -> None:
    if not index_exists(table, index):
        _skip("drop_index", f"{table}.{index}")
        return
    op.drop_index(index, table_name=table)


def execute_data_update(target: str, *statements: str) -> None:
    """Run a data-only migration statement through Alembic's guarded conventions (#988).

    A data migration rewrites rows rather than objects, so it cannot collide with a schema that
    already exists; it still goes through a helper so every revision states its change through this
    module and `test_no_revision_applies_an_unguarded_schema_change` can read it.
    """
    for statement in statements:
        op.execute(sa.text(statement))


# --------------------------------------------------------------------------- constraints
def create_unique_constraint_if_missing(name: str, table: str, columns: Sequence[str]) -> None:
    if not table_exists(table):
        _skip("create_unique_constraint", f"{table}.{name} (table absent)")
        return
    if constraint_exists(table, name):
        _skip("create_unique_constraint", f"{table}.{name}")
        return
    with op.batch_alter_table(table) as batch_op:
        batch_op.create_unique_constraint(name, list(columns))


def create_foreign_key_if_missing(
    name: str, table: str, columns: Sequence[str], ref_table: str, ref_columns: Sequence[str]
) -> None:
    if not table_exists(table) or not table_exists(ref_table):
        _skip("create_foreign_key", f"{table}.{name} (table absent)")
        return
    if foreign_key_exists(table, name):
        _skip("create_foreign_key", f"{table}.{name}")
        return
    with op.batch_alter_table(table) as batch_op:
        batch_op.create_foreign_key(name, ref_table, list(columns), list(ref_columns))


def drop_constraint_if_present(name: str, table: str, *, type_: str) -> None:
    if not table_exists(table):
        _skip("drop_constraint", f"{table}.{name} (table absent)")
        return
    if type_ == "unique" and not constraint_exists(table, name):
        _skip("drop_constraint", f"{table}.{name}")
        return
    if type_ == "foreignkey" and foreign_key_known_absent(table, name):
        _skip("drop_constraint", f"{table}.{name}")
        return
    with op.batch_alter_table(table) as batch_op:
        batch_op.drop_constraint(name, type_=type_)


# --------------------------------------------------------------------------- reporting
def _skip(action: str, target: str, detail: str = "") -> None:
    """Say what was skipped, on the stream Alembic's own step lines go to.

    Silence here is the trap this ticket is about: an upgrade that "succeeded" while quietly doing
    nothing is indistinguishable from one that fixed the schema. Written as one unwrapped line —
    Alembic's `msg()` re-wraps to the terminal width, which would break a grep for the target name —
    and flushed, because a skip is only useful if it appears before the step line that follows it.
    """
    suffix = f" ({detail})" if detail else ""
    messaging.write_outstream(sys.stdout, f"{SKIP_PREFIX} {action} on {target}{suffix}: already present\n")
    sys.stdout.flush()
