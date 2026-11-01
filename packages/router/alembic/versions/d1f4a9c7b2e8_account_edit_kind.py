"""which administrator act an account's history row records (#292)

Revision ID: d1f4a9c7b2e8
Revises: c9e4a2f6d8b3
Create Date: 2026-11-01 18:40:00.000000

`accountedit` was written for one act (#288's credential revocation). #292 adds two more — an
administrator suspending an account, and lifting the suspension — and a page cannot word those three
differently without the row saying which it was. A deactivated account's fleet stopping is the fact an
owner needs explained ("your servers are out of routing, and reactivating brings back what you had
enabled"), which is not the sentence for a revoked key.

Nullable with no default, on #66's rule: a row written before the router distinguished acts means "not
recorded", and any default would relabel every existing #288 revocation as something else.
"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'd1f4a9c7b2e8'
down_revision = 'c9e4a2f6d8b3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotent and index-free for #257's reason: the batched copy-recreate reflects and rebuilds
    # this table's own indexes (`ix_accountedit_user_at` among them), so re-asserting them here would
    # put skip noise in a clean run's output. tests/test_account_disable_gate.py round-trips the
    # revision and asserts the index still serves the history query.
    add_columns_if_missing('accountedit', [
        sa.Column('kind', sa.String(), nullable=True),
    ])


def downgrade() -> None:
    # The column carries no derived state, so dropping it loses nothing a re-run would need: the rows
    # it distinguished stay, only their kind becomes unrecorded again — which is exactly what they
    # were before this revision.
    drop_columns_if_present('accountedit', ['kind'])
