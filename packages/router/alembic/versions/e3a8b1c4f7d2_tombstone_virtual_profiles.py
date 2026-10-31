"""tombstone virtual profiles

#168 gap 2: virtual profiles gain the user/server tombstone symmetry. ``deleted_at``
marks tombstoned profiles; their ``ProfileUser`` grant rows are wiped at tombstone time
(by ``cascade.tombstone_profile``), routing/lists exclude them, and the name survives
for analytics. The old table-level ``UNIQUE (owner_id, name)`` is replaced by a
partial unique index scoped ``WHERE deleted_at IS NULL`` — the #142 pattern — so a
tombstoned profile releases its (owner, name) slot and live rows can never be shadowed.

SQLite cannot drop a table-level constraint, so the column add + constraint drop happen
in one batch rebuild.

Revision ID: e3a8b1c4f7d2
Revises: d9f4a2c7e1b8
Create Date: 2026-10-26 18:45:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel
from alembic import op

from llm_router.schema_migrations import (
    add_column_if_missing,
    create_index_if_missing,
    create_unique_constraint_if_missing,
    drop_column_if_present,
    drop_constraint_if_present,
    drop_index_if_present,
)

revision = 'e3a8b1c4f7d2'
down_revision = 'd9f4a2c7e1b8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('virtual_profile', sa.Column('deleted_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))
    create_index_if_missing(op.f('ix_virtual_profile_deleted_at'), 'virtual_profile', ['deleted_at'], unique=False)
    drop_constraint_if_present('uq_virtual_profile_owner_name', 'virtual_profile', type_="unique")

    # Active-scoped name uniqueness: unique among live profiles only (models.py declares
    # the same partial index; c7d4e1f0a8b2 did the servers/user analogue).
    create_index_if_missing('ix_virtual_profile_owner_name_active', 'virtual_profile',
        ['owner_id', 'name'], unique=True, partial_where='deleted_at IS NULL')


def downgrade() -> None:
    drop_index_if_present('ix_virtual_profile_owner_name_active', 'virtual_profile')
    create_unique_constraint_if_missing('uq_virtual_profile_owner_name', 'virtual_profile', ['owner_id', 'name'])
    drop_index_if_present(op.f('ix_virtual_profile_deleted_at'), 'virtual_profile')
    drop_column_if_present('virtual_profile', 'deleted_at')
