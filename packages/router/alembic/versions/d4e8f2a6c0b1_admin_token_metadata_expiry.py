"""admin API token metadata + expiry (#60)

Adds ``admin_api_token.created_by`` (the user who minted the token — differs from
``user_id`` when an admin issues one for a dedicated operator account) and
``admin_api_token.expires_at`` (an optional hard expiry the auth layer enforces).
Both are nullable, so pre-existing tokens keep working (no expiry, unknown creator)
until an operator sets them.

Revision ID: d4e8f2a6c0b1
Revises: b7d3f0a1c9e4
Create Date: 2026-10-16 19:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_column_if_missing,
    create_foreign_key_if_missing,
    drop_column_if_present,
    drop_constraint_if_present,
)

revision = 'd4e8f2a6c0b1'
down_revision = 'b7d3f0a1c9e4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('admin_api_token', sa.Column('created_by', sa.Integer(), nullable=True))
    add_column_if_missing('admin_api_token', sa.Column('expires_at', sa.DateTime(), nullable=True))
    create_foreign_key_if_missing('fk_admin_api_token_created_by_user', 'admin_api_token', ['created_by'], 'user', ['id'])


def downgrade() -> None:
    drop_constraint_if_present('fk_admin_api_token_created_by_user', 'admin_api_token', type_='foreignkey')
    drop_column_if_present('admin_api_token', 'expires_at')
    drop_column_if_present('admin_api_token', 'created_by')
