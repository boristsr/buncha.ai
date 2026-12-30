"""fleet queue rows (#1176 stage 3, #1219)

Adds the two tables #1176 item 3's shared queue mode reads and writes: ``queueentry`` (waiting
waiters as rows, with #1219's B1 ordering columns and the single-``UPDATE`` award's ``state``) and
``slotreserve`` (each worker's held share of a machine's fleet cap, the rows that decide the cap
while per-worker in-process counters stay authoritative for local headroom).

Dormant groundwork: #985's boot guard still refuses a second worker, so nothing writes these tables
in production until the guard-lift ticket. The stage's acceptance bar is that one worker behaves
identically with the backend installed, and both paths — ``create_all`` and this chain — carry the
same two tables.

Revision ID: e4a9c2f7b1d6
Revises: d3f8a1c6e9b2
Create Date: 2026-12-31 06:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlmodel.sql.sqltypes import AutoString

from buncha_ai.schema_migrations import (
    create_index_if_missing,
    create_table_if_missing,
    drop_table_if_present,
)

# revision identifiers, used by Alembic.
revision = "e4a9c2f7b1d6"
down_revision = "d3f8a1c6e9b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The guarded helpers (#255): a fresh `create_all` already carries both tables, and a re-run
    # reports a skip instead of failing. Index names match what the models' `index=True` builds, so
    # both paths agree on `ix_queueentry_worker_id`.
    create_table_if_missing(
        'queueentry',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('worker_id', AutoString(), nullable=False),
        sa.Column('server_id', sa.Integer(), nullable=False),
        sa.Column('model', AutoString(), nullable=False),
        sa.Column('family', AutoString(), nullable=False),
        # `rank` is quoted through the DDL builder as a plain column; SQLite admits it as an
        # identifier, and the backend's raw SQL quotes it the same way.
        sa.Column('rank', sa.Integer(), nullable=False),
        sa.Column('ladder_band', sa.Integer(), nullable=False),
        sa.Column('owner_flag', sa.Integer(), nullable=False),
        sa.Column('enqueue_time', sa.Float(), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('pushed_at', sa.Float(), nullable=True),
        sa.Column('stand_until', sa.Float(), nullable=True),
        sa.Column('stand_server_id', sa.Integer(), nullable=True),
        sa.Column('allowed', AutoString(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('key_id', sa.Integer(), nullable=True),
        sa.Column('conv_id', AutoString(), nullable=True),
        sa.Column('state', AutoString(), nullable=False),
        sa.Column('granted_by', sa.Integer(), nullable=False),
        sa.Column('granted_at', sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    # The reclamation pass asks "which rows belong to a worker the registry says is dead", and the
    # award's subselect asks "who is still waiting on this machine" — the two reads the table exists
    # for, and both scan without these.
    create_index_if_missing('ix_queueentry_worker_id', 'queueentry', ['worker_id'])
    create_index_if_missing('ix_queueentry_award', 'queueentry', ['server_id', 'state'])
    create_table_if_missing(
        'slotreserve',
        sa.Column('server_id', sa.Integer(), nullable=False),
        sa.Column('worker_id', AutoString(), nullable=False),
        sa.Column('count', sa.Integer(), nullable=False),
        sa.Column('max_concurrent', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint('server_id', 'worker_id'),
    )


def downgrade() -> None:
    # Both tables are stage-3 groundwork nothing has written yet in production; a rollback drops
    # them whole rather than reaching for column-level surgery the guarded helpers do not offer.
    drop_table_if_present('slotreserve')
    drop_table_if_present('queueentry')
