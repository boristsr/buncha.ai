"""model tombstone (#88)

Adds ``servermodel.deleted_at``. When a model disappears from a server that is still online, its
row is no longer hard-deleted: it is tombstoned (``deleted_at`` stamped) so analytics and its
stored context/cost/capabilities survive, while routing and presentation skip it. The stamp is
cleared when the engine advertises the model again ("may be available later"). Existing rows are
live (NULL) until a discovery pass tombstones them.

Revision ID: e8c4f1b6a3d0
Revises: d7b3e0a5c2f9
Create Date: 2026-10-18 10:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'e8c4f1b6a3d0'
down_revision = 'd7b3e0a5c2f9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('servermodel', schema=None) as batch_op:
        batch_op.add_column(sa.Column('deleted_at', sa.DateTime(), nullable=True))
    op.create_index(
        'ix_servermodel_server_deleted', 'servermodel', ['server_id', 'deleted_at'], unique=False
    )


def downgrade() -> None:
    op.drop_index('ix_servermodel_server_deleted', table_name='servermodel')
    with op.batch_alter_table('servermodel', schema=None) as batch_op:
        batch_op.drop_column('deleted_at')
