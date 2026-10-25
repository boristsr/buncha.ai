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

revision = 'e3a8b1c4f7d2'
down_revision = 'd9f4a2c7e1b8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('virtual_profile', schema=None) as batch_op:
        batch_op.add_column(sa.Column('deleted_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))
        batch_op.create_index(batch_op.f('ix_virtual_profile_deleted_at'), ['deleted_at'], unique=False)
        batch_op.drop_constraint('uq_virtual_profile_owner_name', type_="unique")

    # Active-scoped name uniqueness: unique among live profiles only (models.py declares
    # the same partial index; c7d4e1f0a8b2 did the servers/user analogue).
    op.execute(
        'CREATE UNIQUE INDEX ix_virtual_profile_owner_name_active '
        'ON virtual_profile (owner_id, name) WHERE deleted_at IS NULL'
    )


def downgrade() -> None:
    op.execute('DROP INDEX ix_virtual_profile_owner_name_active')
    with op.batch_alter_table('virtual_profile', schema=None) as batch_op:
        batch_op.create_unique_constraint('uq_virtual_profile_owner_name', ['owner_id', 'name'])
        batch_op.drop_index(batch_op.f('ix_virtual_profile_deleted_at'))
        batch_op.drop_column('deleted_at')
