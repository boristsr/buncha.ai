"""model capability metadata (#85)

Adds ``servermodel.capabilities_json`` — a normalized JSON object of capability flags
(``tools`` / ``vision`` / ``audio`` / ``embedding`` / ``reasoning``) read from the engine's native
endpoint. A key present with a bool means the engine reported it; an absent key means "unknown",
which is deliberately distinct from a reported ``False``. Existing rows default to ``{}`` until
their next discovery pass.

Revision ID: d7b3e0a5c2f9
Revises: c9e2f4a7b1d8
Create Date: 2026-10-18 10:15:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'd7b3e0a5c2f9'
down_revision = 'c9e2f4a7b1d8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('servermodel', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('capabilities_json', sa.Text(), nullable=False, server_default='{}')
        )


def downgrade() -> None:
    with op.batch_alter_table('servermodel', schema=None) as batch_op:
        batch_op.drop_column('capabilities_json')
