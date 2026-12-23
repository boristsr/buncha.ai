"""declared context length on a model row (#1071)

Operators can declare the context window for a model whose engine publishes none (DeepSeek's API
listing has only id/object/created/owned_by). Nullable with no default, so absent means unknown and
never zero; precedence is declared > engine-read > absent.

Revision ID: e9a1c4b7d2f6
Revises: d4f1a7c2e9b3
Create Date: 2026-12-23 22:10:00.000000
"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import add_column_if_missing, drop_column_if_present

revision = 'e9a1c4b7d2f6'
down_revision = 'd4f1a7c2e9b3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('servermodel', sa.Column(
        'declared_context_length', sa.Integer(), nullable=True,
    ))


def downgrade() -> None:
    drop_column_if_present('servermodel', 'declared_context_length')
