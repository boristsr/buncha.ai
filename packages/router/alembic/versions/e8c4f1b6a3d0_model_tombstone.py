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

from llm_router.schema_migrations import (
    add_column_if_missing,
    create_index_if_missing,
    drop_column_if_present,
    drop_index_if_present,
)

revision = 'e8c4f1b6a3d0'
down_revision = 'd7b3e0a5c2f9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('servermodel', sa.Column('deleted_at', sa.DateTime(), nullable=True))
    create_index_if_missing(
        'ix_servermodel_server_deleted', 'servermodel', ['server_id', 'deleted_at'], unique=False
    )


def downgrade() -> None:
    drop_index_if_present('ix_servermodel_server_deleted', 'servermodel')
    drop_column_if_present('servermodel', 'deleted_at')
