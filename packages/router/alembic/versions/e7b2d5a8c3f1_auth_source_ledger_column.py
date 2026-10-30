"""how a request authenticated, in the ledger (#208)

Revision ID: e7b2d5a8c3f1
Revises: b8d2f7a4c1e6
Create Date: 2026-10-30 22:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'e7b2d5a8c3f1'
down_revision = 'b8d2f7a4c1e6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #208: which credential a request arrived with — "key" or "anonymous". Nullable with no server
    # default, so every pre-existing row stays NULL, which means "not recorded" rather than either
    # answer: a row written before keyless access existed must never be counted as keyless traffic,
    # the same absent-is-not-a-value rule #66 applies to the token columns. Rows written by a router
    # that has not been upgraded yet insert without the column and keep that meaning.
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.add_column(sa.Column('auth_source', sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.drop_column('auth_source')
