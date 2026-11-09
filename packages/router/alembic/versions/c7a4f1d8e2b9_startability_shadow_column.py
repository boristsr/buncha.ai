"""startability on the shared-backlog shadow row (#397)

Revision ID: c7a4f1d8e2b9
Revises: b4d7e1c9a2f6
Create Date: 2026-11-09 21:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'c7a4f1d8e2b9'
down_revision = 'b4d7e1c9a2f6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # One column, and it answers the question #315's shadow could ask but not answer. Its verdicts
    # compare *what one fleet-wide queue would have chosen* with what this machine's own queue chose,
    # and both halves of that comparison were rule-level: `cross_server` said a better-ranked waiter
    # sat in another machine's queue whose rules permitted this one, and `idle_fill` said a slot went
    # unused while a waiter elsewhere was entitled to it. Neither could say whether this machine could
    # have **begun** that model — whether it was resident, or already loading, or a load away — because
    # the scheduler holds no load-state column and must not reach into `routing/warmth` for one
    # (#227 rule 4). So an `idle_fill` row could not distinguish an under-used machine from a machine
    # that was idle for a reason, and #9's rule that "a load dwarfs generation speed" is exactly why
    # that distinction decides whether filling the slot was a gain or a loss.
    #
    # #397's projection answers it, so the shadow can carry it. `nullable`, no default, no backfill
    # (#66): rows already written were compared by a router that could not see load state, and a value
    # filled in afterwards would be a claim nobody made at the dispatch boundary. The strings come from
    # `routing/startability`'s vocabulary and are a wire format, which is why they are not constrained
    # by an enum at the database layer — adding a state is a code change, not a migration.
    #
    # Recorded only, never filtered on: the pick `backlog_verdict` describes is the same pick #315
    # defined, so a report can put pre-#397 and post-#397 rows in the same histogram and read the new
    # column where it is present.
    add_columns_if_missing('requestlog', [
        sa.Column('backlog_alt_startable', sa.String(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping it loses the measurement and no behaviour: the projection is read by nothing that
    # dispatches, the six verdicts keep their meaning without it, and every other shadow column beside
    # it (#165's residency, #352's flips, #344's eviction) keeps its own.
    drop_columns_if_present('requestlog', ['backlog_alt_startable'])
