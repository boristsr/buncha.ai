"""namespaced virtual profiles

Makes virtual profiles per-user and shareable: adds ``owner_id`` and ``share_scope`` to
``virtual_profile``, replaces the global unique index on ``name`` with a per-owner unique
constraint (so two users may each own a profile of the same name), and adds a ``profile_user``
grant table backing ``share_scope == specific``. Existing rows (none in a fresh DB) default to
the bootstrap admin (id 1) as owner.

Revision ID: b3f1c0a9d2e4
Revises: 7d2e4a9c1b60
Create Date: 2026-10-16 13:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel

from llm_router.schema_migrations import (
    add_column_if_missing,
    create_foreign_key_if_missing,
    create_index_if_missing,
    create_table_if_missing,
    create_unique_constraint_if_missing,
    drop_column_if_present,
    drop_constraint_if_present,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'b3f1c0a9d2e4'
down_revision = '7d2e4a9c1b60'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('virtual_profile', sa.Column('owner_id', sa.Integer(), nullable=False, server_default='1'))
    add_column_if_missing('virtual_profile', sa.Column('share_scope', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
        server_default='owner'))
    drop_index_if_present('ix_virtual_profile_name', 'virtual_profile')
    create_unique_constraint_if_missing('uq_virtual_profile_owner_name', 'virtual_profile', ['owner_id', 'name'])
    create_foreign_key_if_missing('fk_virtual_profile_owner_id', 'virtual_profile', ['owner_id'], 'user', ['id'])

    create_index_if_missing('ix_virtual_profile_name', 'virtual_profile', ['name'], unique=False)

    create_table_if_missing('profile_user',
    sa.Column('profile_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['profile_id'], ['virtual_profile.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
    sa.PrimaryKeyConstraint('profile_id', 'user_id')
    )


def downgrade() -> None:
    drop_index_if_present('ix_virtual_profile_name', 'virtual_profile')
    drop_table_if_present('profile_user')
    drop_constraint_if_present('fk_virtual_profile_owner_id', 'virtual_profile', type_='foreignkey')
    drop_constraint_if_present('uq_virtual_profile_owner_name', 'virtual_profile', type_='unique')
    drop_column_if_present('virtual_profile', 'share_scope')
    drop_column_if_present('virtual_profile', 'owner_id')
