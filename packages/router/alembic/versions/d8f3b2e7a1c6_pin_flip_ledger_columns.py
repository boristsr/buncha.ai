"""pin displacement shadow columns (#352)

Revision ID: d8f3b2e7a1c6
Revises: c9e5a1b7d3f2
Create Date: 2026-11-06 09:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'd8f3b2e7a1c6'
down_revision = 'c9e5a1b7d3f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #352: pins and cache protection are a preference (§6.4), and the maintainer's rule says a
    # client that keeps losing its slot to better-ranked traffic may be flipped to another machine
    # "as long as it's within some reasonable limit so the flip flopping doesn't occur every few
    # seconds". Nothing measured that: #122's gate and #314's order read the pinned server's own
    # counters, so a row could say a client moved off its pin but not whether it was outranked, what
    # a rebuild would cost, or whether moving it again would be the churn the limit forbids.
    #
    # Three nullable columns, no default and no backfill (#66): the rows already in the ledger were
    # routed by a router that weighed none of this, and a verdict written now would be a claim nobody
    # made at the dispatch boundary. No indexes: these are read per row and grouped inside a window
    # already bounded by `ts`, never selected on by routing — the same shape as #165's shadow columns
    # beside them, which is the precedent this follows (record the counterfactual, act on it later).
    #
    # `flip_pinned_server_id` is a bare id with no foreign key on purpose. It names the starved side
    # of the trade — the machine the pin pointed at, which is not `server_id` on a row that moved —
    # for grouping only. It is never joined to render a name, and a viewer who does not own that
    # machine gets it masked (#206), so it must not become a reference a server removal has to
    # maintain.
    add_columns_if_missing('requestlog', [
        sa.Column('flip_verdict', sa.String(), nullable=True),
        sa.Column('flip_pinned_server_id', sa.Integer(), nullable=True),
        sa.Column('flip_cost_ms', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # Losing the counterfactual loses evidence, not a decision: the shadow never acted, so every
    # routing field, the pin state, the queue wait and #341's admission note are untouched, and the
    # ledger keeps counting and grouping exactly as it did before #352.
    drop_columns_if_present('requestlog',
                            ['flip_verdict', 'flip_pinned_server_id', 'flip_cost_ms'])
