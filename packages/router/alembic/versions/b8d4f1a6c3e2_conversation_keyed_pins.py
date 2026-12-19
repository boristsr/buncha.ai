"""connection pins are keyed on the conversation, not the credential (#868)

Ruled 2026-12-19 (comment 27103), on the ticket filed from a live fleet where one key's two conversations
made it bounce between two machines: *"we do actually want per conversation pinning"*, *"Q2, trust the
inference. Q3, start fresh."*

**Start fresh.** The old rows are dropped, not converted. A pin carries `pin_ttl_s` (600 s by default), so
every row in the table at cutover would have expired within ten minutes on its own, and there is no honest
conversion to write: a `(key_id, model)` row says "this credential's traffic for this model went here", and
nothing in the database says which of that key's conversations the row was actually about. Guessing the
newest conversation would pin a stranger's traffic to a machine for the length of the TTL, which is exactly
the contamination #394 filed the pin-preview endpoint for. So the cutover costs a fleet ten minutes of
cold-start affinity and no wrong affinity at all.

The table keeps its name and its `server_id` index; only the primary key changes, from `(key_id, model)` to
`(conversation_id, model)`. The `key_id` foreign key goes with the column: the new id is a content hash the
conversation registry computes, not a row, and it is already owner-scoped (`routing/conversation.py` mixes
the credential id into it), so the scope the foreign key expressed survives without being asserted again.

Revision ID: b8d4f1a6c3e2
Revises: c7d3a5f1e9b4
Create Date: 2026-12-20 09:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel

from buncha_ai.schema_migrations import (
    column_exists,
    create_index_if_missing,
    create_table_if_missing,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'b8d4f1a6c3e2'
down_revision = 'c7d3a5f1e9b4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The gate is the column, not the whole shape: a database whose `connection_pin` already has
    # `conversation_id` was built by this build (SQLModel's own `create_all` on a fresh install, or a
    # rehearsal that already climbed) and must be left alone — #257's lesson is that a re-run create is an
    # unrecoverable `table already exists`, which is why every create here goes through the `_if_missing`
    # helpers.
    if column_exists('connection_pin', 'key_id'):
        drop_table_if_present('connection_pin')
    create_table_if_missing('connection_pin',
        sa.Column('conversation_id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('model', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('server_id', sa.Integer(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['server_id'], ['server.id'], ),
        sa.PrimaryKeyConstraint('conversation_id', 'model'),
    )
    create_index_if_missing('ix_connection_pin_server_id', 'connection_pin', ['server_id'])


def downgrade() -> None:
    # Back to the credential-keyed table, and empty: the rows in the new one carry a conversation id, which
    # is a content hash no `clientkey` row can answer to. Reconstructing `(key_id, model)` from it would
    # mean un-mixing sha256, so a downgrade loses the pins — the same ten minutes of cold affinity the
    # upgrade costs, in the other direction, and cheaper than inventing an affinity for a key that never
    # asked for that machine.
    drop_index_if_present('ix_connection_pin_server_id', 'connection_pin')
    drop_table_if_present('connection_pin')
    create_table_if_missing('connection_pin',
        sa.Column('key_id', sa.Integer(), nullable=False),
        sa.Column('model', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('server_id', sa.Integer(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['key_id'], ['clientkey.id'], ),
        sa.ForeignKeyConstraint(['server_id'], ['server.id'], ),
        sa.PrimaryKeyConstraint('key_id', 'model'),
    )
    create_index_if_missing('ix_connection_pin_server_id', 'connection_pin', ['server_id'])
