"""per-account notification channels (#683)

Adds ``notify_channel``: the notification target an account adds for itself, so a user's alerts
arrive at their own Discord webhook or Gotify rather than only at the router-wide channel.

The ruling of 2026-12-20 (comment 27451) decided the three open questions: a user's channels carry
only events about that user's own things; the router-wide channel stays as it is and users cannot
remove it; and an administrator may neither widen nor narrow somebody else's channels — #141's
owner-or-admin rule explicitly does not apply here, because a notification preference is a personal
preference rather than a shared resource.

Two secret columns, both ciphertext under #247's envelope (the home #325 approved for
``notify_gotify_token``): which one holds the credential depends on the provider. A Discord webhook
URL **is** the credential; for Gotify the target is an ordinary base URL and the app token is the
credential.

Revision ID: e7b3c9d04a12
Revises: d2a6f4c8b3e1
Create Date: 2026-12-21 02:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel
from alembic import op

from buncha_ai.schema_migrations import (
    create_index_if_missing,
    create_table_if_missing,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'e7b3c9d04a12'
down_revision = 'd2a6f4c8b3e1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing('notify_channel',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('provider', sqlmodel.sql.sqltypes.AutoString(length=16), nullable=False),
    sa.Column('label', sqlmodel.sql.sqltypes.AutoString(length=80), nullable=False),
    sa.Column('target_enc', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('token_enc', sqlmodel.sql.sqltypes.AutoString(), nullable=True),
    sa.Column('created_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    create_index_if_missing(op.f('ix_notify_channel_user_id'), 'notify_channel', ['user_id'], unique=False)


def downgrade() -> None:
    # One-way in data only: a channel the account added is the account's own outbound target, and a
    # downgrade that drops the table loses which webhook it was — the same cost every credential table
    # here carries when it is removed. Nothing else keys off these rows, so no other table is touched.
    drop_index_if_present(op.f('ix_notify_channel_user_id'), 'notify_channel')
    drop_table_if_present('notify_channel')
