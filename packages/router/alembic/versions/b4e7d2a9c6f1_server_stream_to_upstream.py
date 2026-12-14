"""per-server stream-to-upstream lever (#434)

Adds ``server.stream_to_upstream``. Where it is on, a caller that asked for a non-streamed completion
goes upstream as ``stream: true`` and the router reassembles the answer into one JSON body, so the
caller's wait stops depending on whether that engine sends its headers before its answer exists.

The column is nullable on purpose and carries **no** server default: the flag's default is not one
number but a per-family statement (ruling 23215 — on for engine families the router has probed, off for
families nobody has measured). NULL is therefore the value that means "the family decides", and it is
what every existing row gets, which leaves a deployed fleet behaving exactly as it did before this
column existed until someone turns the lever on. True and False are the operator's override in either
direction.

Revision ID: b4e7d2a9c6f1
Revises: f3b6d8a2c4e1
Create Date: 2026-12-14 11:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'b4e7d2a9c6f1'
down_revision = 'f3b6d8a2c4e1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # No `server_default`: NULL is a real state here (the family's statement decides), and backfilling
    # existing rows to either boolean would silently turn the mechanism on or off for every server that
    # was registered before this migration ran.
    add_column_if_missing('server', sa.Column('stream_to_upstream', sa.Boolean(), nullable=True))


def downgrade() -> None:
    drop_column_if_present('server', 'stream_to_upstream')
