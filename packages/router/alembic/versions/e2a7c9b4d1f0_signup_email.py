"""signup requires an email

Adds ``pending_signup.email`` so an email captured at sign-up survives admin approval
(§10.4), and enforces active-scoped uniqueness on ``user.email`` via a partial unique
index. The index excludes ``NULL`` emails, so existing accounts that never supplied an
email do not collide with each other; only live, email-bearing accounts reserve one.

Mirrors the username rule in ``c7d4e1f0a8b2``: tombstoned rows are excluded, so a deleted
account frees its email for reuse. Existing data must already satisfy the rule (verified
before the index is created).

Revision ID: e2a7c9b4d1f0
Revises: c7d4e1f0a8b2
Create Date: 2026-10-16 16:40:00.000000

"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = 'e2a7c9b4d1f0'
down_revision = 'c7d4e1f0a8b2'
branch_labels = None
depends_on = None


def _assert_no_active_email_dupes() -> None:
    """Fail loudly if two live accounts share an email — the index cannot be built then.

    NULL emails are ignored: many accounts legitimately have none, and SQL treats NULLs as
    distinct anyway.
    """
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        'SELECT email AS name, COUNT(*) AS n FROM "user" '
        'WHERE deleted_at IS NULL AND email IS NOT NULL '
        'GROUP BY email HAVING n > 1'
    )).fetchall()
    if rows:
        dupes = ", ".join(f"{r[0]!r} x{r[1]}" for r in rows)
        raise RuntimeError(
            f"Cannot enforce active-scoped uniqueness on user.email: live duplicate "
            f"email(s) present ({dupes}). Change or tombstone them before migrating."
        )


def upgrade() -> None:
    op.add_column('pending_signup', sa.Column('email', sa.String(), nullable=True))

    _assert_no_active_email_dupes()
    op.execute(
        'CREATE UNIQUE INDEX ix_user_email_active ON "user" (email) '
        'WHERE deleted_at IS NULL AND email IS NOT NULL'
    )


def downgrade() -> None:
    op.execute('DROP INDEX ix_user_email_active')
    op.drop_column('pending_signup', 'email')
