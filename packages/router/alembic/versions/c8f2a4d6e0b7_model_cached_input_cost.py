"""cached-input price on model costs (#162)

Adds ``servermodel.cost_cached_in_per_mtok``: the USD/Mtok price cached prompt tokens are
billed at. ``cost_in_per_mtok`` stays the base input price billed against the whole prompt,
so the derived uncached premium is ``in − cached`` (the OpenAI/vLLM cache-discount shape).
NULL means "no cached price known" — no server_default, the same unknown-not-zero contract
the #66 cached-token columns keep; like the other cost columns, discovery never rewrites it.

Revision ID: c8f2a4d6e0b7
Revises: b7c9e4f2a6d1
Create Date: 2026-10-22 13:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'c8f2a4d6e0b7'
down_revision = 'b7c9e4f2a6d1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('servermodel') as batch_op:
        batch_op.add_column(sa.Column('cost_cached_in_per_mtok', sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('servermodel') as batch_op:
        batch_op.drop_column('cost_cached_in_per_mtok')
