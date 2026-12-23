"""case-folded uniqueness among live account names

Adds the SQLite expression unique index ``ix_user_username_fold_active`` on ``lower(user.username)``
where ``deleted_at IS NULL`` (#1015). #958 closed the application-level race by checking both halves
of the prefix namespace, but the uniqueness check was still application-level over byte-exact indexes:
two concurrent signups for ``Alice`` and ``alice`` could both commit, and the later row could never
sign in because login resolves case-insensitively by id. The database now refuses the second variant,
including from a second worker or a hand-edited row; tombstoned rows stay excluded by the partial
predicate so a deleted account's name remains reusable.

The ruling recorded that the single live instance has no colliding pair, so the migration applies
directly with no refuse-or-rename branch.

Revision ID: c3e8a1f4b6d2
Revises: b6d1f3a9c2e4
Create Date: 2026-12-23 14:00:00.000000
"""
from __future__ import annotations

from buncha_ai.schema_migrations import (
    create_expression_index_if_missing,
    drop_index_if_present,
)

revision = 'c3e8a1f4b6d2'
down_revision = 'b6d1f3a9c2e4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    create_expression_index_if_missing(
        'ix_user_username_fold_active', 'user', 'lower(username)',
        unique=True, partial_where='deleted_at IS NULL',
    )


def downgrade() -> None:
    drop_index_if_present('ix_user_username_fold_active', 'user')
