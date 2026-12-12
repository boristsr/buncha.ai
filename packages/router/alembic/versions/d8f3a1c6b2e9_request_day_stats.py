"""daily request summaries so raw rows can be pruned without losing the aggregate (#716)

Revision ID: d8f3a1c6b2e9
Revises: c4e7a1b9d5f2
Create Date: 2026-12-13 18:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel
from alembic import op

from buncha_ai.schema_migrations import (
    create_index_if_missing,
    create_table_if_missing,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'd8f3a1c6b2e9'
down_revision = 'c4e7a1b9d5f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The maintainer's ask (#716) was that old records be purged *and* that the statistics survive the
    # purge: "Summarise stats after x days so individual request records aren't required after some
    # period". Until this table the retention job only deleted, so `request_log_retention_days` was a
    # choice between a database that grows forever and a router that forgets its own history at the
    # boundary — 30 days by default, and every token total, wait average and daily volume older than
    # that gone with no trace that it had ever existed.
    #
    # `server_id` is NOT NULL with `0` as "no machine was named", not NULL. SQLite treats NULLs as
    # distinct inside a unique index, so a NULL-keyed group would never conflict with its own next
    # roll-up and a day of door refusals would grow a new summary row every hour forever. `0` is not a
    # machine id (ids start at 1), so the read side can render it as a name rather than a lookup.
    #
    # No account, key, conversation or client column, and no foreign key to one. This table outlives
    # the rows that carried those, and a summary keyed on an account would keep a person's traffic
    # attributable past the window the retention setting promises and past the delete cascade (#293,
    # §10) — a record of them the purge cannot reach. A day and a machine is the finest grain the
    # question "what did this fleet serve last quarter" needs.
    #
    # No backfill, and that is deliberate rather than lazy. The raw rows older than the cutoff are the
    # ones a previous release already deleted, so a backfill could only fold rows that are still live —
    # it would produce a partial history labelled as a full one, which is worse than an empty table an
    # operator can see is new. History starts at the first retention run after this revision.
    create_table_if_missing('requestdaystats',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('day', sqlmodel.sql.sqltypes.AutoString(length=10), nullable=False),
        sa.Column('server_id', sa.Integer(), nullable=False),
        sa.Column('model', sqlmodel.sql.sqltypes.AutoString(length=190), nullable=False),
        sa.Column('requests', sa.Integer(), nullable=False),
        sa.Column('succeeded', sa.Integer(), nullable=False),
        sa.Column('client_error', sa.Integer(), nullable=False),
        sa.Column('server_error', sa.Integer(), nullable=False),
        sa.Column('streamed', sa.Integer(), nullable=False),
        sa.Column('prompt_tokens', sa.Integer(), nullable=False),
        sa.Column('completion_tokens', sa.Integer(), nullable=False),
        sa.Column('cached_tokens', sa.Integer(), nullable=False),
        sa.Column('latency_ms_sum', sa.Integer(), nullable=False),
        sa.Column('latency_ms_count', sa.Integer(), nullable=False),
        sa.Column('ttft_ms_sum', sa.Integer(), nullable=False),
        sa.Column('ttft_ms_count', sa.Integer(), nullable=False),
        sa.Column('queue_wait_ms_sum', sa.Integer(), nullable=False),
        sa.Column('queue_wait_ms_count', sa.Integer(), nullable=False),
        sa.Column('residency_wait_ms_sum', sa.Integer(), nullable=False),
        sa.Column('residency_wait_ms_count', sa.Integer(), nullable=False),
        sa.Column('residency_saved_ms_sum', sa.Integer(), nullable=False),
        sa.Column('warm_gate_ms_sum', sa.Integer(), nullable=False),
        sa.Column('warm_gate_ms_count', sa.Integer(), nullable=False),
        sa.Column('updated_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    create_index_if_missing(op.f('ix_requestdaystats_day'), 'requestdaystats', ['day'], unique=False)
    create_index_if_missing('ix_requestdaystats_day_server_model', 'requestdaystats',
                            ['day', 'server_id', 'model'], unique=True)


def downgrade() -> None:
    # The summaries are derived, so dropping them costs no original information as long as the raw rows
    # are still there — and it loses the only way to read a day the router has already pruned. Nothing
    # is copied back into `requestlog`: the aggregate is a lossy projection, and inventing rows from it
    # would put figures in the ledger that no request produced.
    drop_index_if_present('ix_requestdaystats_day_server_model', 'requestdaystats')
    drop_index_if_present(op.f('ix_requestdaystats_day'), 'requestdaystats')
    drop_table_if_present('requestdaystats')
