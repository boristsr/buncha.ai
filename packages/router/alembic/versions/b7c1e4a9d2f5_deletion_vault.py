"""a deleted account's identity survives its erasure, encrypted and bounded (#293)

Adds ``deletionvault``: one row per erasure, holding the username, email, source addresses, key labels
and counts that #292's anonymization destroys, encrypted under ``LLM_ROUTER_PII_SECRET`` and purged
``deleted_account_pii_retention_days`` later (ceiling 90 days, per-row holds exempt).

The table is the whole of the change: nothing else in the router reads it except
``admin/pii_vault.py`` and the retention job, and no export or page renders it. It starts empty, so an
existing deployment upgrades with nothing kept about anybody until its next erasure — and with no
``LLM_ROUTER_PII_SECRET`` configured it stays empty, because #292's immediate erasure is the default.

Batches the CREATE (``render_as_batch=True`` in ``env.py``), and goes through the skew-tolerant
helpers so a database that a partial release already created cannot break the upgrade (#257).

Revision ID: b7c1e4a9d2f5
Revises: ab6d3f7c2e91
Create Date: 2026-11-03 21:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from llm_router.schema_migrations import (
    create_index_if_missing,
    create_table_if_missing,
    drop_index_if_present,
    drop_table_if_present,
)

revision = 'b7c1e4a9d2f5'
down_revision = 'ab6d3f7c2e91'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_table_if_missing(
        'deletionvault',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        # The ciphertext envelope: `lrk1:<key-id>:<fernet token>`. Text, because a payload of
        # addresses and labels is longer than any identifier column should be.
        sa.Column('pii_enc', sa.Text(), nullable=False),
        sa.Column('key_ref', sa.String(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('hold', sa.Boolean(), nullable=False),
        sa.Column('hold_reason', sa.String(), nullable=True),
        sa.Column('hold_by', sa.String(), nullable=True),
        sa.Column('held_at', sa.DateTime(), nullable=True),
        sa.Column('read_count', sa.Integer(), nullable=False),
        sa.Column('last_read_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], ),
        sa.PrimaryKeyConstraint('id'),
    )
    create_index_if_missing(op.f('ix_deletionvault_user_id'), 'deletionvault', ['user_id'], unique=False)
    # The purge's scan is by age, and it runs every `retention_interval_s` against a table that grows
    # once per deletion: without this the retention job table-scans the vault forever.
    create_index_if_missing('ix_deletionvault_created', 'deletionvault', ['created_at'], unique=False)


def downgrade() -> None:
    # Dropping the vault removes the only copy of identities its subjects can no longer be asked about,
    # so this is a deliberate erasure rather than a rollback convenience.
    drop_index_if_present('ix_deletionvault_created', 'deletionvault')
    drop_index_if_present(op.f('ix_deletionvault_user_id'), 'deletionvault')
    drop_table_if_present('deletionvault')
