"""the shared stamp for runtime settings across workers (#1176 stage 2)

Adds ``settingsepoch``: one row holding how many times a write has changed this instance's settings.
Every write door in ``settings_runtime`` moves only the process that ran it — the cached ``Settings``
instance, and #529's revision counter that retires an outbound client built from an old timeout — so
with a second worker a saved timeout, engine credential or log level was true in one process and not in
the other until that worker restarted (#985 §1).

A write to ``setting`` bumps this row inside its own transaction, so the bump becomes visible to every
other worker at the same instant the write does and never before, and a transaction that rolls back
takes its bump with it. Each worker compares the row with the value it last applied, on its own tick,
and re-reads the whole document when they differ: #839's mechanism, moved from the admission read-set to
the settings object.

The row is seeded here and also created at startup, so a database built by ``create_all`` (tests, and a
first boot on an empty file) gets it without a migration. A row that is missing is read as "trust
nothing", which reloads every tick until the next boot recreates it — slow, and the safe direction.

Revision ID: a7d3e5b8c2f4
Revises: d7a4c2e8b5f1
Create Date: 2026-12-29 09:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from buncha_ai.schema_migrations import (
    create_table_if_missing,
    drop_table_if_present,
)

revision = 'a7d3e5b8c2f4'
down_revision = 'd7a4c2e8b5f1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'settingsepoch',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('epoch', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint('id'),
    )
    # Seed the singleton, guarded by a read rather than by `INSERT OR IGNORE`: the same guard has to be
    # true wherever the chain runs, and #839's row beside it is seeded the same way.
    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM settingsepoch WHERE id = 1")).first() is None:
        conn.execute(
            sa.text("INSERT INTO settingsepoch (id, epoch, updated_at) "
                    "VALUES (1, 0, CURRENT_TIMESTAMP)")
        )


def downgrade() -> None:
    drop_table_if_present('settingsepoch')
