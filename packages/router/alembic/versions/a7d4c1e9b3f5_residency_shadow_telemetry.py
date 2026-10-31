"""conversation residency shadow columns (#165 Phase 2b)

Adds the four nullable ``requestlog`` columns the shadow residency planner records at
dispatch time: whether this request would have interrupted a residency-eligible
conversation, how long the protection window would have held it, what re-prefill that
protection would have saved, and which conversation was being protected.

All four are NULL unless the shadow subsystem is on (``conv_shadow_enabled``, default off),
so a not-yet-upgraded router keeps inserting without them and an existing deployment
changes nothing (#66: NULL is never a fabricated 0). Phase 2 records the counterfactual
only — no admission decision reads these values; Phase 3's enforcement verdicts are mined
from them (#165 §8 Phase-2 acceptance).

Revision ID: a7d4c1e9b3f5
Revises: c6f2a9d4e1b8
Create Date: 2026-10-26 16:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa
import sqlmodel

from llm_router.schema_migrations import (
    add_column_if_missing,
    drop_column_if_present,
)

revision = 'a7d4c1e9b3f5'
down_revision = 'c6f2a9d4e1b8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_column_if_missing('requestlog', sa.Column('shadow_conv_eligible', sa.Boolean(), nullable=True))
    add_column_if_missing('requestlog', sa.Column('shadow_hold_ms', sa.Integer(), nullable=True))
    add_column_if_missing('requestlog', sa.Column('shadow_saved_ms', sa.Integer(), nullable=True))
    add_column_if_missing('requestlog', sa.Column('shadow_interrupt_id', sqlmodel.sql.sqltypes.AutoString(), nullable=True))


def downgrade() -> None:
    drop_column_if_present('requestlog', 'shadow_interrupt_id')
    drop_column_if_present('requestlog', 'shadow_saved_ms')
    drop_column_if_present('requestlog', 'shadow_hold_ms')
    drop_column_if_present('requestlog', 'shadow_conv_eligible')
