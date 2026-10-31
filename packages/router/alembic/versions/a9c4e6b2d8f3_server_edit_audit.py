"""administrator edit audit table (#243)

Adds ``serveredit``: one row per accepted change an administrator makes to a server they do not
own, recording who, when, and a plain-language list of what changed. #243's answer allows an admin
to *reduce* someone else's server (lower its concurrency, hide its models, disable it) and to
rename, revoke or delete it; this table is what makes those visible to the owner instead of
mysterious, and it is what the server card and ``GET /admin/api/v1/servers/{id}/edits`` read.

The actor's username is copied into the row rather than joined to ``user``, so an account renamed
or tombstoned afterwards cannot rewrite history. The table starts empty: an upgrade changes no
data and reports no edits until an admin makes one.

Revision ID: a9c4e6b2d8f3
Revises: f7b3c9d1e5a2
Create Date: 2026-10-30 04:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from llm_router.schema_migrations import (
    create_index_if_missing,
    create_table_if_missing,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'a9c4e6b2d8f3'
down_revision = 'f7b3c9d1e5a2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'serveredit',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('server_id', sa.Integer(), nullable=False),
        sa.Column('actor_id', sa.Integer(), nullable=False),
        sa.Column('actor_name', sa.String(), nullable=False),
        sa.Column('changes_json', sa.Text(), nullable=False, server_default='[]'),
        sa.Column('at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(['actor_id'], ['user.id'], ),
        sa.ForeignKeyConstraint(['server_id'], ['server.id'], ),
        sa.PrimaryKeyConstraint('id'),
    )
    create_index_if_missing('ix_serveredit_actor_id', 'serveredit', ['actor_id'], unique=False)
    create_index_if_missing('ix_serveredit_server_at', 'serveredit', ['server_id', 'at'], unique=False)
    create_index_if_missing(op.f('ix_serveredit_server_id'), 'serveredit', ['server_id'], unique=False)


def downgrade() -> None:
    drop_index_if_present(op.f('ix_serveredit_server_id'), 'serveredit')
    drop_index_if_present('ix_serveredit_server_at', 'serveredit')
    drop_index_if_present('ix_serveredit_actor_id', 'serveredit')
    drop_table_if_present('serveredit')
