"""conversation identity telemetry

Revision ID: d9f4a2c7e1b8
Revises: c8f2a4d6e0b7
Create Date: 2026-10-25 12:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision = 'd9f4a2c7e1b8'
down_revision = 'c8f2a4d6e0b7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #165 Phase 1: conversation identity columns, all nullable with no server default —
    # existing rows stay NULL ("not measured") and a not-yet-upgraded router keeps
    # inserting without them (#66: NULL is never a fabricated 0).
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.add_column(sa.Column('conversation_id', sqlmodel.sql.sqltypes.AutoString(), nullable=True))
        batch_op.add_column(sa.Column('conv_turn_no', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('conv_prefix_blocks', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('conv_chain_chars', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.drop_column('conv_chain_chars')
        batch_op.drop_column('conv_prefix_blocks')
        batch_op.drop_column('conv_turn_no')
        batch_op.drop_column('conversation_id')
