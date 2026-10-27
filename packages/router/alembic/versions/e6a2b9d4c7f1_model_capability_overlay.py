"""capability overlay column (#64)

Adds ``servermodel.capability_overlay_json`` — the capability facts no engine endpoint can report:
the operator's declared tags (``{"declared": {"tools": true}}``) and per-door observations
(``{"protocols": {"anthropic": {"tools": true}}}``, keyed by the #192 protocol names).

``servermodel.capabilities_json`` (#85) stays the engine-reported floor and keeps being rewritten by
discovery; this column is never written by discovery, so a declared tag survives every health cycle
exactly like ``params_json`` (#150) and the cost columns (#162) do. Existing rows default to ``{}``
— an empty overlay means "inherit the floor", so an upgraded router answers every capability question
exactly as it did before.

Revision ID: e6a2b9d4c7f1
Revises: b8e4f1a6d3c2
Create Date: 2026-10-28 04:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'e6a2b9d4c7f1'
down_revision = 'b8e4f1a6d3c2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('servermodel', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('capability_overlay_json', sa.Text(), nullable=False, server_default='{}')
        )


def downgrade() -> None:
    with op.batch_alter_table('servermodel', schema=None) as batch_op:
        batch_op.drop_column('capability_overlay_json')
