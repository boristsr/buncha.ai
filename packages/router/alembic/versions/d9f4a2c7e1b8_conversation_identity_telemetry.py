"""conversation identity telemetry

Revision ID: d9f4a2c7e1b8
Revises: c8f2a4d6e0b7
Create Date: 2026-10-25 12:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel

from llm_router.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'd9f4a2c7e1b8'
down_revision = 'c8f2a4d6e0b7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #165 Phase 1: conversation identity columns, all nullable with no server default —
    # existing rows stay NULL ("not measured") and a not-yet-upgraded router keeps
    # inserting without them (#66: NULL is never a fabricated 0).
    add_column_if_missing('requestlog', sa.Column('conversation_id', sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    add_column_if_missing('requestlog', sa.Column('conv_turn_no', sa.Integer(), nullable=True))
    add_column_if_missing('requestlog', sa.Column('conv_prefix_blocks', sa.Integer(), nullable=True))
    add_column_if_missing('requestlog', sa.Column('conv_chain_chars', sa.Integer(), nullable=True))


def downgrade() -> None:
    drop_column_if_present('requestlog', 'conv_chain_chars')
    drop_column_if_present('requestlog', 'conv_prefix_blocks')
    drop_column_if_present('requestlog', 'conv_turn_no')
    drop_column_if_present('requestlog', 'conversation_id')
