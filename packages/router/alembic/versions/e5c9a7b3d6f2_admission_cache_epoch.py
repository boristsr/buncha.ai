"""admission cache epoch (#839)

Adds ``cacheepoch``: one row holding the generation that bounds how long a *second* worker may answer
admission from #630's in-process read-set. The write hook in ``proxy/admission_cache.py`` can only see
the process it runs in, so a write elsewhere left another worker's cached fleet, grants, blacklist and
model rows in place until that worker ran such a write itself or restarted — unbounded, because #630
ruled no clock.

A write to a watched table bumps this row inside its own transaction, so the bump becomes visible
everywhere the write becomes visible, and a rolled-back transaction takes its bump with it. Every
admission compares the row with the generation its entries were filled under before using one; a
mismatch re-reads. That is the maintainer's option B of 2026-12-14: staleness bounded to one admission,
event-driven, no clock.

The row is seeded here and also created at startup, so a database built by ``create_all`` (tests, and a
first boot on an empty file) gets it without a migration. If it is ever missing the router stops
trusting the read-set entirely rather than trusting it unboundedly — the safe direction, and slower.

Revision ID: e5c9a7b3d6f2
Revises: d4f8a2c6e913
Create Date: 2026-12-14 06:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from buncha_ai.schema_migrations import (
    create_table_if_missing,
    drop_table_if_present,
)

revision = 'e5c9a7b3d6f2'
down_revision = 'd4f8a2c6e913'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'cacheepoch',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('epoch', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint('id'),
    )
    # Seed the singleton. Guarded by a read rather than by `INSERT OR IGNORE`, which is SQLite-only
    # wording: the same guard has to be true wherever the chain runs.
    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM cacheepoch WHERE id = 1")).first() is None:
        conn.execute(
            sa.text("INSERT INTO cacheepoch (id, epoch, updated_at) "
                    "VALUES (1, 0, CURRENT_TIMESTAMP)")
        )


def downgrade() -> None:
    drop_table_if_present('cacheepoch')
