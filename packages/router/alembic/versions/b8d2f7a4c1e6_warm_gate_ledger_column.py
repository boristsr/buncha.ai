"""warm-handoff load window in the ledger (#211)

Revision ID: b8d2f7a4c1e6
Revises: a9c4e6b2d8f3
Create Date: 2026-10-30 14:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision = 'b8d2f7a4c1e6'
down_revision = 'a9c4e6b2d8f3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #211: the warm-gate load window, which the dispatch path already measured and threw away.
    # Nullable with no server default, so every pre-existing row stays NULL — "no gate ran on this
    # attempt", never a 0 the engine never earned (#66). Rows written by a router that has not been
    # upgraded yet insert without the column and keep that same meaning.
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.add_column(sa.Column('warm_gate_ms', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.drop_column('warm_gate_ms')
