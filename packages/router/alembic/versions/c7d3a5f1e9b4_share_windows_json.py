"""scheduled sharing hours (#693)

Adds ``server.share_windows_json``: the weekly schedule that decides **when** a server's
``share_scope`` is in force ("shared 09:00-17:00 Mon-Fri" — ruling 23305, option A).

The default is ``'[]'``, and ``'[]'`` means **no schedule**: shared whenever the scope allows, which is
what every server that has never had a window does today. Writing that default into existing rows is
therefore behaviourally a no-op — a deployed fleet keeps routing exactly as it did before this column
existed until an owner draws a window.

JSON text rather than child rows, for the reason #99 gave for ``model_selection_json`` beside it: it is
one small document the owner replaces whole, it round-trips through the config export whole (ruling
24662 ¶4), and nothing needs to ask the database about a single window.

Revision ID: c7d3a5f1e9b4
Revises: a6c1e4f8b2d7
Create Date: 2026-12-15 09:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'c7d3a5f1e9b4'
down_revision = 'a6c1e4f8b2d7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('server', sa.Column(
        'share_windows_json',
        sa.Text(),
        nullable=False,
        server_default='[]',
    ))


def downgrade() -> None:
    drop_column_if_present('server', 'share_windows_json')
