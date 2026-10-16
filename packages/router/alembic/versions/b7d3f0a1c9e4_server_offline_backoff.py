"""offline-server backoff (#32)

Adds ``server.backoff_attempt`` (consecutive failed health probes since the last success) and
``server.backoff_until`` (the wall-clock time before which the router will next retry the server).
These drive the exponential ``Retry-After`` returned for requests to models cached on a server
while it is offline / degraded / disabled. Existing rows start with no backoff (attempt 0, no
next-retry time), so the feature is a no-op until a server actually fails a probe.

Revision ID: b7d3f0a1c9e4
Revises: a1f3c7e9b042
Create Date: 2026-10-16 18:40:00.000000

"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = 'b7d3f0a1c9e4'
down_revision = 'a1f3c7e9b042'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.add_column(
            sa.Column('backoff_attempt', sa.Integer(), nullable=False, server_default='0')
        )
        batch_op.add_column(
            sa.Column('backoff_until', sa.DateTime(), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.drop_column('backoff_until')
        batch_op.drop_column('backoff_attempt')
