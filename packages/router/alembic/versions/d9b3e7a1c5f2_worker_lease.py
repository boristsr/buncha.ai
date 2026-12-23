"""single-worker lease row checked at boot (#985)

Adds the ``workerlease`` singleton row. Every queue, slot counter, pin, warmth entry, rate-guard
bucket and background loop is per-process; with two workers on one database rate guards multiply,
alerts/probes/prewarm run twice, retention compaction fails on the busy file, and the fleet queue
cannot wake a waiter parked in another process. The second process now refuses to start while a
live worker holds the lease; a clean shutdown deletes the row and a crashed worker's heartbeat goes
stale so a restart can take over.

Revision ID: d9b3e7a1c5f2
Revises: c4f2a8b6d1e3
Create Date: 2026-12-23 12:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel

from buncha_ai.schema_migrations import (
    create_table_if_missing,
    drop_table_if_present,
)

revision = 'd9b3e7a1c5f2'
down_revision = 'c4f2a8b6d1e3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'workerlease',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('worker_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('pid', sa.Integer(), nullable=False),
        sa.Column('hostname', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=False),
        sa.Column('heartbeat_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    drop_table_if_present('workerlease')
