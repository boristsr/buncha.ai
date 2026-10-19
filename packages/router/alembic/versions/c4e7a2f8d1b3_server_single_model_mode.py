"""per-server single-model mode (#98)

Adds ``server.single_model_mode`` — a per-server admission flag for engines that keep
only one model resident (llama.cpp / LM Studio / oMLX). When enabled the router runs
concurrent requests on this server only if they all target the same model; a
different-model request queues until the current model's in-flight requests drain,
which stops the model-churn that killed in-flight requests during load tests.
``server_default`` backfills every existing server to False (the historical
interleaving behaviour), so enabling the flag is always a deliberate operator choice.

Revision ID: c4e7a2f8d1b3
Revises: a3d7e1c9f4b2
Create Date: 2026-10-19 22:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'c4e7a2f8d1b3'
down_revision = 'a3d7e1c9f4b2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default backfills every existing server to False; the ORM supplies the
    # default for new rows, so the column stays NOT NULL with no ambiguity for either path.
    with op.batch_alter_table('server') as batch_op:
        batch_op.add_column(
            sa.Column('single_model_mode', sa.Boolean(), nullable=False, server_default=sa.text('0'))
        )


def downgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.drop_column('single_model_mode')
