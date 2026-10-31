"""audit rows say which surface wrote them (#285)

Adds ``serveredit.source``: the trail #243 D keeps for "an administrator changed a server somebody
else owns" records *who* and *what* but not *how the change arrived*, so an owner reading "admin
edited" cannot tell a settings change made over the REST API from an agent credential revoked from
the admin panel — two things with very different consequences for their machine.

The column is nullable and left NULL for existing rows. Those rows were written before the router
knew the difference, and inferring a surface for them would put words in the ledger that nobody
wrote (#66's discipline: a history row states what was recorded, not what is plausible). Every write
from this revision on supplies one of `rest`, `web`, `config_import`; `record_edit` refuses a value
outside that set, so the vocabulary stays machine-readable.

No behaviour rides on the column — routing, health and sharing read nothing from it. It only makes
the trail readable, which is why no backfill is attempted and no index is added: reads are always by
`server_id`, already indexed by ``ix_serveredit_server_at``.

Revision ID: b7d2f1a8c3e6
Revises: a4c8e2f7d1b5
Create Date: 2026-11-01 09:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'b7d2f1a8c3e6'
down_revision = 'a4c8e2f7d1b5'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # No `server_default`: NULL is the answer "this row never said", and a default would make every
    # pre-existing row claim a surface it was never written with.
    add_column_if_missing('serveredit', sa.Column('source', sa.Text(), nullable=True))


def downgrade() -> None:
    drop_column_if_present('serveredit', 'source')
