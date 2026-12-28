"""worker registry and named leader leases (#1176)

Adds ``workernode`` (one row per live router process, heartbeated) and ``leaderlease`` (one row per
fleet loop naming the worker entitled to run it). #985 inventoried what a second worker duplicates:
alerts delivered N times, engines probed N times, last-writer-wins dashboard rows, and retention's
compaction contending with itself. The registry answers "how many workers are serving", which every
per-worker budget has to divide by; the lease answers "who does this loop", so exactly one worker
does it however many are live. Both are inert while #985's singleton guard refuses a second process.

Revision ID: c8e3a5f1d7b2
Revises: b2e4f6a8c1d3
Create Date: 2026-12-27 20:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel

from buncha_ai.schema_migrations import (
    create_index_if_missing,
    create_table_if_missing,
    drop_table_if_present,
)

revision = 'c8e3a5f1d7b2'
down_revision = 'b2e4f6a8c1d3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'workernode',
        sa.Column('worker_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('pid', sa.Integer(), nullable=False),
        sa.Column('hostname', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=False),
        sa.Column('heartbeat_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('worker_id'),
    )
    # The prune and the live read both ask "who is heartbeating since X"; without this index the
    # retention pass scans the table on every cadence, and the table is the one thing a
    # multi-worker deployment writes on a fixed interval.
    create_index_if_missing('ix_workernode_heartbeat', 'workernode', ['heartbeat_at'])
    create_table_if_missing(
        'leaderlease',
        sa.Column('name', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('holder', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('pid', sa.Integer(), nullable=False),
        sa.Column('hostname', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('acquired_at', sa.DateTime(), nullable=False),
        sa.Column('heartbeat_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('name'),
    )


def downgrade() -> None:
    drop_table_if_present('leaderlease')
    drop_table_if_present('workernode')
