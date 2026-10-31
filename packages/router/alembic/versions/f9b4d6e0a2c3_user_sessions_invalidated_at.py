"""password changes revoke the browser sessions issued before them

Adds ``user.sessions_invalidated_at`` (#276). A session cookie whose issue stamp is earlier
than this column is refused even though its signature is still valid, so rotating a password —
the step a user takes when their account behaves oddly, and the step an administrator takes
when they suspect a takeover — evicts whoever copied the cookie beforehand.

Nullable, and deliberately not backfilled: an account that has never rotated a password has no
stamp and therefore no old cookie to refuse, which is today's behaviour. The column is compared
in ``auth/deps.py``, where the user row is already loaded, so ``read_session_cookie`` stays free
of a database read (#183's writer-slot rule).

Batches the ALTER (``render_as_batch=True`` in ``env.py``) because SQLite cannot add a column to
a table in place otherwise.

Revision ID: f9b4d6e0a2c3
Revises: f8a2c5d9b3e1
Create Date: 2026-10-31 12:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'f9b4d6e0a2c3'
down_revision = 'f8a2c5d9b3e1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('sessions_invalidated_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('sessions_invalidated_at')
