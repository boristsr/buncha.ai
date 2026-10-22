"""nested-router override flag (#139)

Adds ``server.allow_nested_router``: an explicit opt-in for pointing ``engine_url`` at
another LLM Router instance. Discovery detects a router upstream from the router's own
surface (admin-API namespace, unauthenticated admin gate, the exact liveness pair,
namespaced model ids) and by default *refuses* the server — nested queues and timeouts,
doubled health checks and ``server/model`` ids inside model ids make routing-to-a-router
unsupported. A refused server caches the ``llm_router`` fingerprint, tombstones its
cached models and is held degraded; this column records the operator's deliberate
override, in which case the detected models are recorded and routed as advertised.

``server_default`` backfills every existing server to False (#98's single_model_mode
precedent), so an already-misconfigured fleet starts being refused the moment it is
re-probed; flipping the flag is always a deliberate operator choice.

Revision ID: b7c9e4f2a6d1
Revises: f6a1d3c8b5e2
Create Date: 2026-10-22 09:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'b7c9e4f2a6d1'
down_revision = 'f6a1d3c8b5e2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default backfills every existing server to False; the ORM supplies the
    # default for new rows, so the column stays NOT NULL with no ambiguity for either path.
    with op.batch_alter_table('server') as batch_op:
        batch_op.add_column(
            sa.Column('allow_nested_router', sa.Boolean(), nullable=False, server_default='0')
        )


def downgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.drop_column('allow_nested_router')
