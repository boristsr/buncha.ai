"""wire-protocol dimension (#192)

Adds ``server.protocols_json``: a plain JSON list of the client-facing API dialects this
server's engine actually speaks ("openai", "anthropic"). Routing is same-protocol
pass-through (#163, #192): a client request may only reach servers that speak the client's
protocol, so this column is the routing eligibility filter's protocol half.

Discovery records the set on a fingerprint cycle only — the engine-fingerprint cadence —
after probing the origin with inference-free answers (the ``/v1/messages`` method and
validation replies; see proxy/protocols.py). An empty stored value means "never probed":
OpenAI only, so ``server_default='[]'`` keeps every existing server behaving exactly as it
did before #192 and no data migration is needed. An admin's manual pin (PATCH protocols)
survives ordinary health cycles and is deliberately re-derived by an explicit re-probe.

Revision ID: c6f2a9d4e1b8
Revises: e3a8b1c4f7d2
Create Date: 2026-10-26 09:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'c6f2a9d4e1b8'
down_revision = 'e3a8b1c4f7d2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default backfills every existing server to "[]"; the ORM supplies the default
    # for new rows, so the column stays NOT NULL with no ambiguity for either path.
    with op.batch_alter_table('server') as batch_op:
        batch_op.add_column(
            sa.Column('protocols_json', sa.Text(), nullable=False, server_default='[]')
        )


def downgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.drop_column('protocols_json')
