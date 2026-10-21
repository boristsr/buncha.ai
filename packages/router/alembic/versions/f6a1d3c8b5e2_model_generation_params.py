"""per-model generation defaults (#150)

Adds ``servermodel.params_json``: a free-form JSON object of top-level request fields the
router injects into chat completions / completions / responses bodies, but only where the
request left the field unset — per (server, bare engine model id). Like the cost columns,
discovery never rewrites this column, so an admin-set default survives re-discovery.
``server_default`` backfills every existing row with "no defaults".

Revision ID: f6a1d3c8b5e2
Revises: c4e7a2f8d1b3
Create Date: 2026-10-21 09:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'f6a1d3c8b5e2'
down_revision = 'c4e7a2f8d1b3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('servermodel') as batch_op:
        batch_op.add_column(
            sa.Column(
                'params_json',
                sa.Text(),
                nullable=False,
                server_default='{}',
            )
        )


def downgrade() -> None:
    with op.batch_alter_table('servermodel') as batch_op:
        batch_op.drop_column('params_json')
