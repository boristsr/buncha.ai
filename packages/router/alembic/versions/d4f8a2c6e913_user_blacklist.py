"""user routing blacklist (#691)

A user's opt-out from routing their traffic through particular servers: one row per
exclusion, of one server (`server_id`) or of one owner's whole fleet (`owner_id`,
present and future servers alike — the row names the owner, not a list of machines).

The two partial unique indexes are the race-proof backstop behind the handler's
duplicate checks, scoped `WHERE ... IS NOT NULL` because a row carries exactly one of
the two columns and Alembic cannot express a partial index through `op.create_index`
(#142 / #257's chain pattern).

Revision ID: d4f8a2c6e913
Revises: e6a2b4c8d173
Create Date: 2026-12-13 12:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    create_index_if_missing,
    create_table_if_missing,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'd4f8a2c6e913'
down_revision = 'e6a2b4c8d173'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing('userblacklist',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('server_id', sa.Integer(), nullable=True),
    sa.Column('owner_id', sa.Integer(), nullable=True),
    sa.PrimaryKeyConstraint('id')
    )
    create_index_if_missing('uq_userblacklist_server', 'userblacklist', ['user_id', 'server_id'],
        unique=True, partial_where='server_id IS NOT NULL')
    create_index_if_missing('uq_userblacklist_owner', 'userblacklist', ['user_id', 'owner_id'],
        unique=True, partial_where='owner_id IS NOT NULL')


def downgrade() -> None:
    drop_index_if_present('uq_userblacklist_owner', 'userblacklist')
    drop_index_if_present('uq_userblacklist_server', 'userblacklist')

    drop_table_if_present('userblacklist')