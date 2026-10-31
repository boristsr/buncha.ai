"""browser-session epoch table (#247)

Adds ``sessionepoch``: one row holding the epoch that rides inside every session cookie. Bumping it
invalidates every browser session at once — including cookies still signed by a secret this process
accepts, which is the half of a ``LLM_ROUTER_SESSION_SECRET`` rotation that a kept-accepted old
secret would otherwise leave alive.

It is a table rather than a ``Setting`` row because ``reset_runtime_settings()`` deletes every
``Setting`` row, and "reset all settings" must not sign the operator out of the admin UI. The row is
created by the router at startup if it is missing, so an empty table here means epoch 0 — sessions
issued before this change simply stop working on the upgrade, which is the safe direction to fail.

Revision ID: f7b3c9d1e5a2
Revises: e6a2b9d4c7f1
Create Date: 2026-10-30 02:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    create_table_if_missing,
    drop_table_if_present,
)

revision = 'f7b3c9d1e5a2'
down_revision = 'e6a2b9d4c7f1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'sessionepoch',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('epoch', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('env_value', sa.String(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    drop_table_if_present('sessionepoch')
