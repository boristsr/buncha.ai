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

from alembic import op
import sqlalchemy as sa
import sqlmodel


revision = 'b3f1c0a9d2e4'
down_revision = '7d2e4a9c1b60'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('virtual_profile', schema=None) as batch_op:
        batch_op.add_column(sa.Column('owner_id', sa.Integer(), nullable=False, server_default='1'))
        batch_op.add_column(
            sa.Column('share_scope', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                      server_default='owner')
        )
        batch_op.drop_index('ix_virtual_profile_name')
        batch_op.create_unique_constraint('uq_virtual_profile_owner_name', ['owner_id', 'name'])
        batch_op.create_foreign_key('fk_virtual_profile_owner_id', 'user', ['owner_id'], ['id'])

    op.create_index('ix_virtual_profile_name', 'virtual_profile', ['name'], unique=False)

    op.create_table('profile_user',
    sa.Column('profile_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['profile_id'], ['virtual_profile.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
    sa.PrimaryKeyConstraint('profile_id', 'user_id')
    )


def downgrade() -> None:
    op.drop_index('ix_virtual_profile_name', table_name='virtual_profile')
    op.drop_table('profile_user')
    with op.batch_alter_table('virtual_profile', schema=None) as batch_op:
        batch_op.drop_constraint('fk_virtual_profile_owner_id', type_='foreignkey')
        batch_op.drop_constraint('uq_virtual_profile_owner_name', type_='unique')
        batch_op.drop_column('share_scope')
        batch_op.drop_column('owner_id')
