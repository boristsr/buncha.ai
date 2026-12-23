"""a route's row can carry one sentence about what its callers saw

Adds ``route_verdict.note`` (#913). The structured-decision doors answer a caller's request with the
engine's own complaint sometimes — a `/v1/systemone` call refused because the build was not started with
a logprobs mode that can produce a decision's calibrated answer is the one that started this ticket — and
the router relays that sentence and then forgets it. The card had nowhere to put what the fleet had
already learned, so an operator reading a machine that answers `/v1/decisions` badly had only the ledger
row for one caller to find it.

One sentence, written by a caller's request rather than by the battery. That is the first fact this column
has to survive: `store_matrix` deletes and replaces a server's rows on every cycle, so anything recorded
outside a cycle needs a writer that does not go through it, and a note's own row says `unmeasured` with
`source = native-read`. #317's tier rule, kept by #330, is what makes that safe rather than merely
convenient — `native-read` is outside `ROUTING_TRUSTED_SOURCES`, so a note can never take a host out of
candidacy or skip its load, whatever the sentence says.

Nullable-free with a `""` default rather than nullable, because "nothing to report" is the state of almost
every row and an empty string reads as that without a `None` branch in each reader. Not backfilled: there
is nothing to backfill from, since no router recorded these observations before this column existed.

Batches the ALTER (``render_as_batch=True`` in ``env.py``) because SQLite cannot add a column to a table
in place otherwise.

Revision ID: c7e2f4a0b3d5
Revises: b6d1f3a9c2e4
Create Date: 2026-12-23 13:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'c7e2f4a0b3d5'
down_revision = 'b6d1f3a9c2e4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing(
        'route_verdict',
        sa.Column('note', sa.Text(), nullable=False, server_default=''),
    )


def downgrade() -> None:
    drop_column_if_present('route_verdict', 'note')
