"""engine fingerprint (#87)

Adds ``server.engine_type`` / ``engine_version`` / ``engine_detected_at`` — the inference-engine
family (vllm / ollama / llama.cpp / lmstudio / openai) discovery fingerprints from the shape of the
endpoint's native model/version endpoints, plus the version it reports and when it was detected.
All nullable: existing servers stay NULL until their next successful discovery probe.

Revision ID: c9e2f4a7b1d8
Revises: f5a9c3b7e1d2
Create Date: 2026-10-18 09:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'c9e2f4a7b1d8'
down_revision = 'f5a9c3b7e1d2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('server', sa.Column('engine_type', sa.String(), nullable=True))
    add_column_if_missing('server', sa.Column('engine_version', sa.String(), nullable=True))
    add_column_if_missing('server', sa.Column('engine_detected_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    drop_column_if_present('server', 'engine_detected_at')
    drop_column_if_present('server', 'engine_version')
    drop_column_if_present('server', 'engine_type')
