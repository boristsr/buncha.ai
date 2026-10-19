"""per-server model availability control (#99)

Adds ``server.model_access_mode`` (blocklist / allowlist / disabled) and
``server.model_selection_json`` (the selected bare engine ids as a JSON array). The selection
lives on the *server*, not on the per-model rows, so a re-discovery can never silently
re-enable a deliberately blocked model. ``server_default`` backfills every existing server to
the historical behaviour: blocklist mode with an empty selection = all discovered models
available.

Revision ID: a3d7e1c9f4b2
Revises: e8c4f1b6a3d0
Create Date: 2026-10-19 09:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = 'a3d7e1c9f4b2'
down_revision = 'e8c4f1b6a3d0'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.add_column(
            sa.Column(
                'model_access_mode',
                sa.Enum('blocklist', 'allowlist', 'disabled', name='modelaccessmode'),
                nullable=False,
                server_default='blocklist',
            )
        )
        batch_op.add_column(
            sa.Column(
                'model_selection_json',
                sa.Text(),
                nullable=False,
                server_default='[]',
            )
        )


def downgrade() -> None:
    with op.batch_alter_table('server') as batch_op:
        batch_op.drop_column('model_selection_json')
        batch_op.drop_column('model_access_mode')
