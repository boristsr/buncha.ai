"""router-derived load estimate on gate-less machines (#1102)

Revision ID: b2e4f6a8c1d3
Revises: e9a1c4b7d2f6
Create Date: 2026-12-23 22:00:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'b2e4f6a8c1d3'
down_revision = 'e9a1c4b7d2f6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #1102 (Option F2): gate-less machines had no load column of their own, so a model swap's
    # seconds sat inside TTFT and no ledger row could separate them from prefill. These two nullable
    # columns record the router's own flip predicate (`router_flip`) and a derived load window
    # (`router_gate_estimate_ms`), never reusing `warm_gate_ms`, whose meaning stays the warm gate's
    # measured window (#211). No default and no backfill: NULL means the question was not asked or
    # no estimate could be computed, distinct from a real 0 (#66).
    add_columns_if_missing('requestlog', [
        sa.Column('router_flip', sa.Boolean(), nullable=True),
        sa.Column('router_gate_estimate_ms', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    drop_columns_if_present('requestlog', ['router_flip', 'router_gate_estimate_ms'])
