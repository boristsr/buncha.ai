"""on-demand model benchmark table (#413)

Adds ``modelbenchmark``: one immutable row per operator-asked benchmark of one (server, model) pair,
holding the fixed job that was run (prompt size, output size) and the three round trips it produced —
first answer, identical answer asked again, and the same prompt asked for a fixed output. #413 exists
because every engine cost the routing work prices itself from is *observed* from traffic, so a model
nobody asked a machine for has no numbers at all, and the one term the maintainer's hand-over ruling
names — the prefill cache a swap discards — has never been measured, because measuring it means
deliberately re-sending a prompt across a state change.

The table starts empty and nothing about an upgrade changes routing: a row appears only when a person
presses *Benchmark* on a server they own, or posts the matching admin route. Like #243's edit audit,
this is history rather than state — a run is never overwritten, so the freshness of a figure is
readable from its `at` instead of being assumed.

Revision ID: d5a9c2f7b1e8
Revises: c7a4f1d8e2b9
Create Date: 2026-11-19 00:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from llm_router.schema_migrations import (
    create_index_if_missing,
    create_table_if_missing,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'd5a9c2f7b1e8'
down_revision = 'c7a4f1d8e2b9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'modelbenchmark',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('server_id', sa.Integer(), nullable=False),
        sa.Column('model_id', sa.String(), nullable=False),
        sa.Column('at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column('requested_by', sa.Integer(), nullable=True),
        sa.Column('prompt_chars', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('output_tokens', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('start_state', sa.String(), nullable=True),
        sa.Column('observed_load_ms', sa.Integer(), nullable=True),
        sa.Column('first_answer_ms', sa.Integer(), nullable=True),
        sa.Column('resident_answer_ms', sa.Integer(), nullable=True),
        sa.Column('generate_ms', sa.Integer(), nullable=True),
        sa.Column('prompt_tokens', sa.Integer(), nullable=True),
        sa.Column('completion_tokens', sa.Integer(), nullable=True),
        sa.Column('ok', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('status', sa.Integer(), nullable=True),
        sa.Column('note', sa.String(), nullable=False, server_default=''),
        sa.ForeignKeyConstraint(['requested_by'], ['user.id'], ),
        sa.ForeignKeyConstraint(['server_id'], ['server.id'], ),
        sa.PrimaryKeyConstraint('id'),
    )
    create_index_if_missing(op.f('ix_modelbenchmark_server_id'), 'modelbenchmark', ['server_id'], unique=False)
    create_index_if_missing(op.f('ix_modelbenchmark_requested_by'), 'modelbenchmark', ['requested_by'], unique=False)
    # The read every surface makes: "the latest run for this pair", and "this server's runs in the
    # budget window". Both are (server, model, time) or (server, time) prefixes of this one index.
    create_index_if_missing('ix_modelbenchmark_server_model_at', 'modelbenchmark',
                            ['server_id', 'model_id', 'at'], unique=False)


def downgrade() -> None:
    drop_index_if_present('ix_modelbenchmark_server_model_at', 'modelbenchmark')
    drop_index_if_present(op.f('ix_modelbenchmark_requested_by'), 'modelbenchmark')
    drop_index_if_present(op.f('ix_modelbenchmark_server_id'), 'modelbenchmark')
    drop_table_if_present('modelbenchmark')
