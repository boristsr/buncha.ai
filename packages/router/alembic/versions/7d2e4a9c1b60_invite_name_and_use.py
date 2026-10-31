"""invite name and use

Adds a friendly ``name`` label to ``invite_code`` and an ``invite_use`` table that records
every account a (possibly multi-use) code created, so used/expired codes can show who signed
up under them instead of only the most recent user.

Revision ID: 7d2e4a9c1b60
Revises: 08fb94109f04
Create Date: 2026-10-16 00:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel
from alembic import op

from llm_router.schema_migrations import (
    add_column_if_missing,
    create_index_if_missing,
    create_table_if_missing,
    drop_column_if_present,
    drop_index_if_present,
    drop_table_if_present,
)

revision = '7d2e4a9c1b60'
down_revision = '08fb94109f04'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('invite_code', sa.Column('name', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
        server_default=''))

    create_table_if_missing('invite_use',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('code', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('used_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['code'], ['invite_code.code'], ),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    create_index_if_missing(op.f('ix_invite_use_code'), 'invite_use', ['code'], unique=False)
    create_index_if_missing(op.f('ix_invite_use_user_id'), 'invite_use', ['user_id'], unique=False)


def downgrade() -> None:
    drop_index_if_present(op.f('ix_invite_use_code'), 'invite_use')
    drop_index_if_present(op.f('ix_invite_use_user_id'), 'invite_use')

    drop_table_if_present('invite_use')

    drop_column_if_present('invite_code', 'name')
