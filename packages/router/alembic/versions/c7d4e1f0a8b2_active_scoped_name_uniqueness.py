"""active-scoped name uniqueness indexes

Enforces at the DB layer that server names and usernames are unique among *active*
(non-tombstoned) rows only, via partial unique indexes scoped by
``WHERE deleted_at IS NULL``. Tombstoned rows are excluded from the index, so a name
becomes reusable once every copy of it has been deleted, while a live row can never be
shadowed by a concurrent duplicate (the race-proof backstop behind the application-layer
checks in ``admin/name_checks.py``).

Drops the old global unique index on ``user.username`` and replaces it with the
active-scoped one. Existing data must already satisfy the rule (verified before creating
the indexes).

Revision ID: c7d4e1f0a8b2
Revises: b3f1c0a9d2e4
Create Date: 2026-10-16 15:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from llm_router.schema_migrations import (
    create_index_if_missing,
    drop_index_if_present,
)

revision = 'c7d4e1f0a8b2'
down_revision = 'b3f1c0a9d2e4'
branch_labels = None
depends_on = None


def _assert_no_active_dupes(table: str, column: str) -> None:
    """Fail loudly if any two live rows share a name — the index cannot be built then."""
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        f'SELECT "{column}" AS name, COUNT(*) AS n FROM "{table}" '
        f'WHERE deleted_at IS NULL GROUP BY "{column}" HAVING n > 1'
    )).fetchall()
    if rows:
        dupes = ", ".join(f"{r[0]!r} x{r[1]}" for r in rows)
        raise RuntimeError(
            f"Cannot enforce active-scoped uniqueness on {table}.{column}: live duplicate "
            f"name(s) present ({dupes}). Rename or tombstone them before migrating."
        )


def upgrade() -> None:
    _assert_no_active_dupes('server', 'name')
    _assert_no_active_dupes('user', 'username')

    # user.username: global unique -> active-scoped unique.
    drop_index_if_present('ix_user_username', 'user')
    create_index_if_missing('ix_user_username_active', 'user', ['username'],
        unique=True, partial_where='deleted_at IS NULL')

    # server.name: no index -> active-scoped unique.
    create_index_if_missing('ix_server_name_active', 'server', ['name'],
        unique=True, partial_where='deleted_at IS NULL')


def downgrade() -> None:
    drop_index_if_present('ix_server_name_active', 'server')
    drop_index_if_present('ix_user_username_active', 'user')
    create_index_if_missing('ix_user_username', 'user', ['username'], unique=True)
