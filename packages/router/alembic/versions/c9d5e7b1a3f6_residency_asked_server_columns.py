"""a residency hold names the machine it was priced against (#532)

Revision ID: c9d5e7b1a3f6
Revises: e5b7d3a9c4f2
Create Date: 2026-12-01 12:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'c9d5e7b1a3f6'
down_revision = 'e5b7d3a9c4f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #532's ruling (2026-12-01), on the gap #531 (`af9ff25`) left open rather than closed. A residency
    # hold protects a pair on **one** machine, and the acting gate is asked per candidate — but SPEC-Q1's
    # fleet award (#497) makes the queue the fleet's, so the box that hands out the slot is whichever
    # allowed machine freed one first. `scheduler.py`'s `_stand_owed` is per-machine on purpose: a stand
    # owed to A says nothing about B's warm copy, so B may award that waiter, including while its hold
    # against A is still running. The consequence #531 did not remove is that a request can pay a wait
    # priced against a machine it never serves, and no column says so: `residency_wait_ms` gives the
    # seconds, `server_id` gives the machine that answered, and the machine the seconds were spent
    # predicting is nowhere in the row.
    #
    # `requestlog.residency_asked_server_id` — the machine the gate was asked about on the candidate walk,
    # which is the box the request queued against and the box its wait was priced against before the queue.
    # Compared with `server_id` it is the measurement #532 was opened to get: equal means the hold
    # defended the box that served, different means it defended one the request walked away from.
    #
    # `requestlog.residency_reask_server_id` — the machine it was asked about afterwards, after the award
    # moved the request (#531's re-ask). It is also the first time this ledger can show at all that a
    # dispatch was moved by the fleet award: until now that fact existed only as the `fleet_award_rehome`
    # log line, which is why #531 was found by reading a ledger by hand.
    #
    # Both are NULL exactly where that question was never asked — residency off on that box, a body with no
    # conversation identity, or #531's single re-ask bound already spent — because "not asked" and "asked and
    # owed nothing" are two facts and the instrument has to keep them apart (#66). No backfill and no index:
    # a router that never moved a request never made the prediction, and the read that wants these is the
    # window scan over the ledger `scripts/queue_guard.py` already makes. Both are bare ids with no foreign
    # key, like `flip_pinned_server_id` and `chain_rehome_server_id`: the row outlives the machine, and an
    # instrument column must not become a link a server removal has to maintain (#206).
    add_columns_if_missing('requestlog', [
        sa.Column('residency_asked_server_id', sa.Integer(), nullable=True),
        sa.Column('residency_reask_server_id', sa.Integer(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping these loses the ability to tell a defended box from a predicted one — the routing behaviour
    # they describe stays exactly as #531 shipped it, so a downgrade removes the measurement, not the
    # mechanism. No backfill either way: the rows themselves survive in both directions.
    drop_columns_if_present('requestlog', [
        'residency_asked_server_id', 'residency_reask_server_id',
    ])
