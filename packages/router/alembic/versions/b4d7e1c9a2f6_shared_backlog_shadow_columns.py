"""shared-backlog shadow columns (#315)

Revision ID: b4d7e1c9a2f6
Revises: a3f8d2c6b9e1
Create Date: 2026-11-06 18:10:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'b4d7e1c9a2f6'
down_revision = 'a3f8d2c6b9e1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #315's target design — one queue of waiters, each carrying an allowed-server rule, a freed slot
    # going to the best-ranked waiter that machine can serve now — reverses two rules written down
    # today (§4.5's terminal `queue_timeout`, and the owner pass being absolute on one's own server).
    # The ticket's acceptance bar is that no rank's wait grows past today's equivalent, and that claim
    # cannot be made from a test suite: it needs the counterfactual computed against live traffic. So
    # this revision holds the comparison only, and the dispatcher decides nothing with it.
    #
    # Five nullable columns, no default and no backfill (#66), the same shape as #165's residency
    # shadow, #352's flip columns and #344's eviction columns beside them: rows already written were
    # dispatched by a router that never compared the two queues, so a verdict added afterwards would be
    # a claim nobody made at the dispatch boundary. No indexes — these are read per row and grouped
    # inside a window already bounded by `ts`, and routing never selects on them.
    #
    # `backlog_alt_model` is a model id string with no foreign key, like #344's `shadow_evict_model`:
    # it names the model the preferred waiter wanted, which may be one this machine cannot serve and
    # may no longer list. `backlog_alt_rank` is a bare integer for the same reason — §6.1's rank is a
    # fact about a priority combination at that instant, not a reference to a key that may be gone.
    add_columns_if_missing('requestlog', [
        sa.Column('backlog_verdict', sa.String(), nullable=True),
        sa.Column('backlog_alt_rank', sa.Integer(), nullable=True),
        sa.Column('backlog_alt_wait_ms', sa.Integer(), nullable=True),
        sa.Column('backlog_alt_model', sa.String(), nullable=True),
        sa.Column('backlog_alt_count', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # The shadow acted on nothing, so dropping it loses evidence and no behaviour: the per-server
    # queues, the owner pass, #98's gate, #154's affinity, #352's flip columns and #344's eviction
    # columns all keep their own meaning, and the ledger keeps counting and grouping as before #315.
    drop_columns_if_present(
        'requestlog',
        ['backlog_verdict', 'backlog_alt_rank', 'backlog_alt_wait_ms',
         'backlog_alt_model', 'backlog_alt_count'],
    )
