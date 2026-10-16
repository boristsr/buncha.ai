"""cached vs uncached input tokens (#66)

Adds ``requestlog.cached_tokens`` — the portion of the prompt the engine reported as served
from a prompt/KV cache (OpenAI/vLLM ``usage.prompt_tokens_details.cached_tokens``, or
Anthropic-style ``cache_read_input_tokens``). Nullable: NULL means "the engine did not report
it", which is deliberately distinct from a genuine 0 ("nothing was cached"). Existing rows are
left NULL; uncached input is derived at read time as ``prompt_tokens - cached_tokens``.

Revision ID: f5a9c3b7e1d2
Revises: d4e8f2a6c0b1
Create Date: 2026-10-16 10:05:00.000000

"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = 'f5a9c3b7e1d2'
down_revision = 'd4e8f2a6c0b1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.add_column(sa.Column('cached_tokens', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('requestlog', schema=None) as batch_op:
        batch_op.drop_column('cached_tokens')
