"""the marker that says a server row is a peer's catalog (#1177 stage 1, part 3)

A verified peer's models are ingested into an ordinary `direct` server row named after the peer's
handle (`peering/catalog.py`), because routing speaks in server rows: the health cycle, discovery,
admission and the Servers page then do their normal work on a federation without any special path.

`server.peer_id` is what marks that row as a relationship rather than a machine. It is read where a
relationship must not be treated as one — eligibility offers a federated row only to a caller that
named the peer's prefix (#1186), the Servers card refuses a rename, a re-point and a lone delete of it
(#1177 §4.1), and deleting the peer tombstones the row through the ordinary server path.

A marker on the row rather than a lookup by name, because a peer handle becomes reusable once its peer
is tombstoned (§4's partial indexes cover live rows only). A live server whose name happens to equal a
dead peer's handle is an ordinary machine, and the marker is the only fact that can tell the two apart.

Nullable with no default, so every row written before peering keeps reading as a machine.

Revision ID: d7a4c2e8b5f1
Revises: b6d8e2f4a9c3
Create Date: 2026-12-28 17:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    create_index_if_missing,
    drop_column_if_present,
    drop_index_if_present,
)

revision = 'd7a4c2e8b5f1'
down_revision = 'b6d8e2f4a9c3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing(
        'server',
        sa.Column('peer_id', sa.Integer(), nullable=True),
    )
    # The reads this column serves are the bulk ones: "which live rows are federated", asked by
    # eligibility on every request and by the peer routes on every state change.
    create_index_if_missing('ix_server_peer_id', 'server', ['peer_id'])


def downgrade() -> None:
    drop_index_if_present('ix_server_peer_id', 'server')
    drop_column_if_present('server', 'peer_id')
