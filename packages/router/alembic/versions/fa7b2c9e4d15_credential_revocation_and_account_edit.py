"""an opt-in password change can retire bearer credentials too

Adds two things for #288:

* ``user.credentials_invalidated_at`` — the bearer half of a password change, written only when the
  change was made with "require all clients to login again" ticked. An admin API token or client key
  whose ``created_at`` is at or before it is refused; the rows survive, so per-key statistics (#168)
  and ``RequestLog.key_id`` attribution keep working. Nullable and not backfilled: an account that
  never ticked the box keeps every credential it issued, which is today's behaviour.
* ``accountedit`` — the record of an administrator doing it to somebody else's account (#243's answer
  D applied to an account instead of a server): who acted, when, and what stopped. Rows are written
  with plain sentences and no credential material.

Both are additive, so an existing deployment upgrades without anything being revoked: a NULL stamp
refuses nothing, and the new table starts empty.

Batches the ALTER (``render_as_batch=True`` in ``env.py``) because SQLite cannot add a column in
place otherwise.

Revision ID: fa7b2c9e4d15
Revises: f9b4d6e0a2c3
Create Date: 2026-10-31 14:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from llm_router.schema_migrations import (
    add_column_if_missing,
    create_index_if_missing,
    create_table_if_missing,
    drop_column_if_present,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'fa7b2c9e4d15'
down_revision = 'f9b4d6e0a2c3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('user', sa.Column('credentials_invalidated_at', sa.DateTime(), nullable=True))

    create_table_if_missing(
        'accountedit',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('actor_id', sa.Integer(), nullable=False),
        sa.Column('actor_name', sa.String(), nullable=False),
        sa.Column('changes_json', sa.Text(), nullable=False),
        sa.Column('at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['actor_id'], ['user.id'], ),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
        sa.PrimaryKeyConstraint('id'),
    )
    create_index_if_missing(op.f('ix_accountedit_actor_id'), 'accountedit', ['actor_id'], unique=False)
    create_index_if_missing(op.f('ix_accountedit_user_id'), 'accountedit', ['user_id'], unique=False)
    create_index_if_missing('ix_accountedit_user_at', 'accountedit', ['user_id', 'at'], unique=False)


def downgrade() -> None:
    drop_index_if_present('ix_accountedit_user_at', 'accountedit')
    drop_index_if_present(op.f('ix_accountedit_user_id'), 'accountedit')
    drop_index_if_present(op.f('ix_accountedit_actor_id'), 'accountedit')
    drop_table_if_present('accountedit')
    drop_column_if_present('user', 'credentials_invalidated_at')
