"""manual server enable/disable toggle (#33)

Adds ``server.enabled`` — an operator-controlled on/off switch that is independent of health.
A disabled server is never a routing candidate, even while its tunnel is connected or a probe
reports it online. Existing rows are backfilled to enabled (the pre-toggle behaviour), so the
switch is a no-op until an operator deliberately turns a server off.

Revision ID: a1f3c7e9b042
Revises: e2a7c9b4d1f0
Create Date: 2026-10-16 17:20:00.000000

"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = 'a1f3c7e9b042'
down_revision = 'e2a7c9b4d1f0'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default backfills every existing server to enabled (1); the ORM supplies the
    # default for new rows, so the column stays NOT NULL with no ambiguity for either path.
    with op.batch_alter_table('server') as batch_op:
        batch_op.add_column(
            sa.Column('enabled', sa.Boolean(), nullable=False, server_default=sa.text('1'))
        )


def downgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.drop_column('enabled')
