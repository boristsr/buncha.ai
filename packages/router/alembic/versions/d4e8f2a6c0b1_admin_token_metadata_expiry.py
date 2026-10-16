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

from alembic import op
import sqlalchemy as sa


revision = 'd4e8f2a6c0b1'
down_revision = 'b7d3f0a1c9e4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('admin_api_token') as batch_op:
        batch_op.add_column(sa.Column('created_by', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('expires_at', sa.DateTime(), nullable=True))
        batch_op.create_foreign_key(
            'fk_admin_api_token_created_by_user', 'user', ['created_by'], ['id']
        )


def downgrade() -> None:
    with op.batch_alter_table('admin_api_token') as batch_op:
        batch_op.drop_constraint('fk_admin_api_token_created_by_user', type_='foreignkey')
        batch_op.drop_column('expires_at')
        batch_op.drop_column('created_by')
