"""per-key waiting bound (#342)

One nullable column on ``clientkey``: the exception an admin names for one credential, beside the
router-wide ``queue_per_key_depth``.

Nullable is the whole design, not a default. A key minted before this column has no exception, and the
answer it deserves is the router-wide number it already queued under — so ``NULL`` reads "inherit" rather
than a number that would silently re-bind every existing key. A stored ``0`` is the opposite exception:
this key's line is unbounded, which is #342's named-lift half and follows the convention #407 enforces
wherever a queue knob has an off value.

No backfill, no index: the value is read from the key row on the authentication path that already loads
it, and the bound itself is counted in the live queue, not in the schema.

Revision ID: b7d3f0a6c2e4
Revises: f2c8a4e6b7d1
Create Date: 2026-11-27 09:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'b7d3f0a6c2e4'
down_revision = 'f2c8a4e6b7d1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('clientkey', sa.Column('waiting_bound', sa.Integer(), nullable=True))


def downgrade() -> None:
    # Dropping this leaves every key queueing under the router-wide number, which is what they did
    # before the column existed; nothing measured is lost because no ledger row was written for it.
    drop_column_if_present('clientkey', 'waiting_bound')
