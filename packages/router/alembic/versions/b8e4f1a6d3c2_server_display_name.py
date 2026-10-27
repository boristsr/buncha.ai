"""server display-name label (#207)

Adds ``server.display_name`` — a free-text label an operator gives a server so the UI and the
analytics rows can read "Studio Mac" instead of `Galloping-Goliath`. It is decoration only: the
slug in ``server.name`` stays the addressing key for `<server>/<model>` public ids, bare-id
prefix matching, share scopes and request-log attribution, so this column is never used in id
resolution, uniqueness checks, or routing, and carries no unique index.

Nullable with no server default: an existing row keeps showing its slug until someone sets a
label, so upgrading an instance changes nothing about how its servers are addressed or displayed.

Revision ID: b8e4f1a6d3c2
Revises: a7d4c1e9b3f5
Create Date: 2026-10-28 02:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'b8e4f1a6d3c2'
down_revision = 'a7d4c1e9b3f5'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('server', schema=None) as batch_op:
        batch_op.add_column(sa.Column('display_name', sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('server', schema=None) as batch_op:
        batch_op.drop_column('display_name')
