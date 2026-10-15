"""invite name and use

Adds a friendly ``name`` label to ``invite_code`` and an ``invite_use`` table that records
every account a (possibly multi-use) code created, so used/expired codes can show who signed
up under them instead of only the most recent user.

Revision ID: 7d2e4a9c1b60
Revises: 08fb94109f04
Create Date: 2026-10-16 00:10:00.000000

"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
import sqlmodel


revision = '7d2e4a9c1b60'
down_revision = '08fb94109f04'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('invite_code', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('name', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                      server_default='')
        )

    op.create_table('invite_use',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('code', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('used_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['code'], ['invite_code.code'], ),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('invite_use', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_invite_use_code'), ['code'], unique=False)
        batch_op.create_index(batch_op.f('ix_invite_use_user_id'), ['user_id'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('invite_use', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_invite_use_code'))
        batch_op.drop_index(batch_op.f('ix_invite_use_user_id'))

    op.drop_table('invite_use')

    with op.batch_alter_table('invite_code', schema=None) as batch_op:
        batch_op.drop_column('name')
