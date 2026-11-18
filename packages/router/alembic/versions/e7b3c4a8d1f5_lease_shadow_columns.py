"""rotation-lease shadow columns (#381 Phase 1)

Six nullable columns on ``requestlog``, written where #333's swap guard decides whether a
single-model machine may change hands, and acted on by nothing. #344's five beside them answer a
pairwise question — *is pushing this resident out worth this load*. These answer the per-machine one
#381's ruling asked for: **who owns this machine now, and who waits for it** — the model the grace half
of the lease rule keeps it on or releases it from, how long the caller wanting another would wait, the
waiting that answer spends (callers and accrued seconds), and the machine's own rotation clock, whose
distribution is the number #381's ceiling must be chosen from.

Phase 1 deliberately ships no ceiling: the maintainer ruled on 2026-11-18 that a hand-over costs
*swap time plus the prefill cache it discards*, and the second term had never been measured anywhere
in the system. #413 measures it on demand and #411 calibrates a simulator from it; these columns are
what makes the rotation intervals readable from live traffic in the meantime, which is why the shadow
is on by default — the deployment is a container nobody can shell into, and a measurement that waits
for someone to switch it on in a UI they have never opened is a measurement that does not happen.

No defaults, no backfill and no indexes (#66): rows already written were routed by a router that asked
this question about no machine, so a verdict added afterwards would be a claim nobody made at the
dispatch boundary. They are read per row and grouped inside a window already bounded by ``ts``.

Revision ID: e7b3c4a8d1f5
Revises: d5a9c2f7b1e8
Create Date: 2026-11-19 05:05:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'e7b3c4a8d1f5'
down_revision = 'd5a9c2f7b1e8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    add_columns_if_missing('requestlog', [
        sa.Column('shadow_lease_verdict', sa.String(), nullable=True),
        sa.Column('shadow_lease_owner', sa.String(), nullable=True),
        sa.Column('shadow_lease_hold_ms', sa.Integer(), nullable=True),
        sa.Column('shadow_lease_wait_ms', sa.Integer(), nullable=True),
        sa.Column('shadow_lease_waiters', sa.Integer(), nullable=True),
        sa.Column('shadow_lease_age_ms', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # The shadow never acted, so dropping it loses evidence and nothing else. #333's swap cooldown,
    # #400's quiet period and #344's eviction pricing keep their own meaning and their own columns,
    # and the ledger keeps counting and grouping exactly as it did before #381.
    drop_columns_if_present(
        'requestlog',
        ['shadow_lease_verdict', 'shadow_lease_owner', 'shadow_lease_hold_ms',
         'shadow_lease_wait_ms', 'shadow_lease_waiters', 'shadow_lease_age_ms'],
    )
