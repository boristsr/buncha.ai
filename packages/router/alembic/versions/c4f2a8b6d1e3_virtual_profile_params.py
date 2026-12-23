"""virtual-model generation defaults (#992)

Adds ``virtualprofile.params_json``: the same JSON-object defaults shape as
``servermodel.params_json`` (#150), editable through the admin REST/SSR/MCP/config doors. When a
request routes through a virtual model, generation parameters merge field by field: request >
profile > answering model row. ``server_default`` backfills every existing row with "no defaults".

Revision ID: c4f2a8b6d1e3
Revises: b6d1f3a9c2e4
Create Date: 2026-12-23 11:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'c4f2a8b6d1e3'
down_revision = 'b6d1f3a9c2e4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('virtual_profile', sa.Column(
        'params_json',
        sa.Text(),
        nullable=False,
        server_default='{}',
    ))


def downgrade() -> None:
    drop_column_if_present('virtual_profile', 'params_json')
