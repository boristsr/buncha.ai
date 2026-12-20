"""a residency wait is attributed to one machine, and so is the shadow's (#532)

Revision ID: d2a6f4c8b3e1
Revises: b8d4f1a6c3e2
Create Date: 2026-12-20 20:20:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from buncha_ai.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'd2a6f4c8b3e1'
down_revision = 'b8d4f1a6c3e2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #532's ruling of 2026-12-20, answering the two questions its record half left open.
    #
    # Q1: `residency_wait_ms` was the **sum** of both asks (#531 kept it that way and flagged the choice
    # for review; this ruling reverses it). A request the fleet award moved is asked twice — once of the
    # box it queued against, once of the box that granted — and a summed wait reads identically whether
    # those seconds defended the machine that served or one the request walked away from. `c9d5e7b1a3f6`
    # put the two machine ids on the row; a sum cannot be read against a pair of ids, because each term
    # belongs to a different one. So the wait is split along the same seam:
    #
    # `requestlog.residency_reask_wait_ms` — the second ask's wait, the one that pairs with
    # `residency_reask_server_id`. `residency_wait_ms` now holds only the first ask's, the one that pairs
    # with `residency_asked_server_id`. Reports wanting the caller's total residency wait add the two, and
    # every aggregate in this codebase that kept meaning "what the caller really waited" now adds them.
    # What the split buys is #541's waste count — seconds spent defending a machine the request never
    # served — as a subtraction rather than a reading of the code.
    #
    # NULL stays "that ask never happened", 0 stays "asked and owed nothing" (#66). A row written before
    # this revision has a `residency_wait_ms` that may be a sum and no re-ask term: that is the honest
    # reading of an instrument that has not decided where the seconds came from, and nothing backfills it.
    #
    # Q2: the residency shadow gets the machine id the acting columns already have. The shadow is asked of
    # the machine the walk queued against, so on a row the award moved its numbers describe a box that is
    # not `server_id` — exactly the ambiguity #532 removed from the acting half. It matters now because
    # #381's ruling (comment 27428) gave a shadow measurement a deciding role behind a knob: when that
    # knob is on, a reader has to know which machine the shadow priced. Bare id, no foreign key, NULL
    # where the question was never asked, like every instrument column before it (#206, #66).
    add_columns_if_missing('requestlog', [
        sa.Column('residency_reask_wait_ms', sa.Integer(), nullable=True),
        sa.Column('shadow_residency_server_id', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # The split reverses cleanly in schema and not in meaning: the two waits go back to being one summed
    # number only if something adds them, and this does not — a downgrade drops the second term and leaves
    # the first ask's wait in `residency_wait_ms`, so a downgraded router under-reports the moved rows it
    # writes. That is the same one-way cost every instrument column here carries. The shadow machine id
    # goes back to being inferable only from the row's own candidate, which is what it was before this
    # ticket. The rows themselves survive in both directions.
    drop_columns_if_present('requestlog', [
        'residency_reask_wait_ms', 'shadow_residency_server_id',
    ])
