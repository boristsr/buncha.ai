"""deployment-wide notification channels (#1230)

Makes ``notify_channel.user_id`` nullable. A row with ``user_id IS NULL`` is the deployment's own
channel, managed by administrators from the Settings page; every event reaches it, exactly the way the
router-wide settings channel does, and it is an extra recipient beside that channel rather than a
replacement for it (#683 Q2 — the settings' Gotify keeps firing exactly as today).

The maintainer ruled 2026-12-29 (comment 39436) for the sentinel row over a separate table or a
settings-held list: one table, one delivery path, one masking rule. #683's owner-only rule then holds
structurally rather than by convention — every account-facing query filters ``WHERE user_id = ?``, and
SQL never matches NULL against ``= ?``, so a sentinel row cannot appear in anyone's list and the
owner-only API's ``row.user_id != user_id`` check answers 404 for a sentinel exactly as it does for
another account's row.

Revision ID: b8d2f4a6c9e1
Revises: a7d3e5b8c2f4
Create Date: 2026-12-29 03:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from buncha_ai.schema_migrations import set_column_nullable

revision = 'b8d2f4a6c9e1'
down_revision = 'a7d3e5b8c2f4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The guarded helper (#255): SQLite has no in-place ALTER for nullability, so this is the batched
    # copy-recreate, and a database that already says nullable (a fresh `create_all`, or a re-run)
    # reports a skip instead of failing. The type is stated because the batch alter carries it into
    # the rebuilt table, and the recreation carries the column's index across, so nothing re-asserts
    # `ix_notify_channel_user_id` afterwards (#257's clean-run rule).
    set_column_nullable('notify_channel', 'user_id', existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    # Making `user_id` NOT NULL again is only safe after the rows this revision made possible are
    # gone: a deployment channel has no account to reattribute it to, and inventing one is the lie
    # the nullable column exists to prevent. They are removed rather than backfilled — the same
    # one-way-in-data cost every credential table here carries when it is rolled back.
    op.execute("DELETE FROM notify_channel WHERE user_id IS NULL")
    set_column_nullable('notify_channel', 'user_id', existing_type=sa.Integer(), nullable=False)