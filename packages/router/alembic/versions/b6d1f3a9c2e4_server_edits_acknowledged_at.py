"""an owner can dismiss the "an administrator changed this server" line

Adds ``server.edits_acknowledged_at`` (#978). The card's alert line is built from the newest recorded
foreign edit, and until now nothing cleared it: an administrator's one change to someone's machine
stayed on the owner's card forever, and the only way to make it stop was to wait for a newer edit to
push it down — which never happens on a server nobody touches again.

The stamp is a cutoff, not a deletion. ``serveredit`` rows are the audit trail (#243 D), and they stay
readable on the trail page, over REST, and after a tombstone (#168). A dismiss says only "I have read
everything up to this instant"; a *new* foreign edit is later than the stamp, so the alert returns by
itself, which is why this is not a mute.

Nullable, and deliberately not backfilled: a server whose owner has never dismissed anything has no
stamp and therefore shows its newest edit, which is today's behaviour. One column rather than a
seen-row per viewer because there is exactly one viewer — the card builds the line from
``s.owner_id == user.id``, so a grantee never sees it and an administrator's own card carries nothing.
Same shape as ``user.sessions_invalidated_at`` (#276), which states the same
"everything before this instant is stale" fact.

Batches the ALTER (``render_as_batch=True`` in ``env.py``) because SQLite cannot add a column to a
table in place otherwise.

Revision ID: b6d1f3a9c2e4
Revises: e7b3c9d04a12
Create Date: 2026-12-23 10:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'b6d1f3a9c2e4'
down_revision = 'e7b3c9d04a12'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('server', sa.Column('edits_acknowledged_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    drop_column_if_present('server', 'edits_acknowledged_at')
