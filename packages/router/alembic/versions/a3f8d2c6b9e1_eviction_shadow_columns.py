"""resident-model eviction shadow columns (#344)

Revision ID: a3f8d2c6b9e1
Revises: e1c7a9f4b2d8
Create Date: 2026-11-06 12:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'a3f8d2c6b9e1'
down_revision = 'e1c7a9f4b2d8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #344 is #165's Phase 3: the maintainer's answer on #313 allows a load to evict an *unused*
    # resident model "as long as it doesn't violate any of our thrash prevention cooldown timers",
    # and requires the act to be *priced* first — #165's cold-prefill economics against the queueing
    # the swap removes. Nothing in the ledger today answers either half: a row can say a machine was
    # skipped for `model_swap_cooldown` (#333) without saying whether the model it was holding was
    # actually free, or what the swap would have cost the conversation that comes back.
    #
    # Five nullable columns, no default and no backfill (#66), same shape as #165's shadow columns
    # and #352's flip columns beside them: rows already written were routed by a router that priced
    # nothing, so a verdict added afterwards would be a claim nobody made at the dispatch boundary.
    # No indexes — these are read per row and grouped inside a window already bounded by `ts`, and
    # routing never selects on them.
    #
    # `shadow_evict_model` is a model id string, not a foreign key: the resident model a load of the
    # wanted model would push out, which may be a model this server no longer even lists. It is
    # evidence about a cache, not a reference to a row.
    add_columns_if_missing('requestlog', [
        sa.Column('shadow_evict_verdict', sa.String(), nullable=True),
        sa.Column('shadow_evict_model', sa.String(), nullable=True),
        sa.Column('shadow_evict_cost_ms', sa.Integer(), nullable=True),
        sa.Column('shadow_evict_saved_ms', sa.Integer(), nullable=True),
        sa.Column('shadow_evict_waiters', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # The shadow never acted, so dropping it loses evidence and nothing else: admission, the #333
    # swap cooldown, the residency shadow and #352's flip columns keep their own meaning, and the
    # ledger keeps counting and grouping as it did before #344.
    drop_columns_if_present(
        'requestlog',
        ['shadow_evict_verdict', 'shadow_evict_model', 'shadow_evict_cost_ms',
         'shadow_evict_saved_ms', 'shadow_evict_waiters'],
    )
