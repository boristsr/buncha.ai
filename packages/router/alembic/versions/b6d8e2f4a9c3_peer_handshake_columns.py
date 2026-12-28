"""the handshake's columns on the peer row (#1177 stage 1, part 2)

Four columns, all of them the state a handshake needs to be finishable and honest:

* `remote_code_enc` — the code the *peer's* router minted for us, in #247's envelope. Our dial carries it
  to their challenge door, so unlike our own code (which is only ever checked, and therefore hashed) it
  has to be usable, which is the same reason a server's engine key is encrypted.
* `challenge_nonce`, `challenge_issued_at` — the freshness anchor this router issued to that peer. They
  live in the row rather than in one worker's memory because #1176's whole point is that a request may
  be answered by any worker: a nonce held per-process would refuse a peer whose challenge was issued by
  a different worker.
* `last_error` — why the last handshake failed, in the refusal's own words. An operator looking at a peer
  that has stayed `invited` needs the reason, and the remote router will not repeat it here.

Nullable with no defaults, so an upgraded database keeps every existing peer exactly as it was: a peer
invited under the previous build has no nonce and no remote code, which is what `invited` already meant.

Revision ID: b6d8e2f4a9c3
Revises: e4b7d2f9a1c6
Create Date: 2026-12-28 15:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'b6d8e2f4a9c3'
down_revision = 'e4b7d2f9a1c6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing(
        'peer',
        sa.Column('remote_code_enc', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
    )
    add_column_if_missing(
        'peer',
        sa.Column('challenge_nonce', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
    )
    add_column_if_missing(
        'peer',
        sa.Column('challenge_issued_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True),
    )
    add_column_if_missing(
        'peer',
        sa.Column('last_error', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
    )


def downgrade() -> None:
    drop_column_if_present('peer', 'last_error')
    drop_column_if_present('peer', 'challenge_issued_at')
    drop_column_if_present('peer', 'challenge_nonce')
    drop_column_if_present('peer', 'remote_code_enc')
