"""why a route gap was attempted, in the ledger (#234)

Revision ID: f8a2c5d9b3e1
Revises: e7b2d5a8c3f1
Create Date: 2026-10-30 23:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'f8a2c5d9b3e1'
down_revision = 'e7b2d5a8c3f1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #234 Part 2: the attempt row already says the engine answered "no such route"; this says why the
    # router asked at all — never tried on this server, remembered and then forgotten by a fingerprint
    # cycle or the TTL, or already known on a surface that does not consult the memory. Nullable with no
    # server default, so every pre-existing row stays NULL, which means "not recorded" rather than any
    # of those answers: a gap row written before this column existed must not read as a fresh discovery,
    # the same absent-is-not-a-value rule #66 applies to the token columns and #208 to `auth_source`.
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.add_column(sa.Column('gap_reason', sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.drop_column('gap_reason')
