"""start-now / wait-for-warm shadow columns (#475)

Revision ID: a7d4e6c9b2f8
Revises: e4c7a9d2b5f8
Create Date: 2026-11-28 09:30:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'a7d4e6c9b2f8'
down_revision = 'e4c7a9d2b5f8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # #475: SPEC-Q2 (#314) queues a request only where no eligible candidate can begin it this instant,
    # and `proxy/router.py::_prefer_startable` implements exactly that — so a machine holding this model
    # resident but finishing another caller's turn always loses to an idle one, and nothing in the walk
    # ever asked what starting on the idle machine cost. The maintainer named that gap while reviewing
    # `docs/routing-principles.md` ("Waiting 1 turn might be better than paying a prefill on another
    # machine") and ruled on 2026-11-28 that it is measured before it is balanced: record both sides of
    # the choice, print one number, change no dispatch.
    #
    # Five nullable columns, no default and no backfill (#66). The rows already in the ledger were
    # ordered by a router that was not asked this question, and writing a verdict now would be a claim
    # nobody made at the dispatch boundary. No indexes: like #165's and #352's shadow columns beside them,
    # these are read per row and grouped inside a window already bounded by `ts`, and nothing in routing
    # selects on them.
    #
    # `warm_wait_spared_server_id` names the starved side — the warm machine the order passed over, which
    # is never `server_id` on a row that reached an engine — for grouping only. It is deliberately a bare
    # id with no foreign key, following `flip_pinned_server_id`: it is never joined to render a name, a
    # viewer who does not own that machine gets it masked (#206), and a server removal must not have to
    # maintain a reference into a counterfactual.
    # `warm_wait_drain_measured` keeps the estimate's own confidence on the row: True when the wait came
    # from that machine's queue depth times its measured mean served time, False when it is the one-second
    # floor #362 answers with when nothing was measured. Without it a reader cannot tell a projection from
    # a floor, and the ratio #475 asks to be printed would silently compare against the shortest wait the
    # estimate is allowed to claim.
    add_columns_if_missing('requestlog', [
        sa.Column('warm_wait_verdict', sa.String(), nullable=True),
        sa.Column('warm_wait_spared_server_id', sa.Integer(), nullable=True),
        sa.Column('warm_wait_ms', sa.Integer(), nullable=True),
        sa.Column('warm_wait_cost_ms', sa.Integer(), nullable=True),
        sa.Column('warm_wait_drain_measured', sa.Boolean(), nullable=True),
    ])


def downgrade() -> None:
    # Losing the counterfactual loses evidence, not a decision: the shadow never acted, so #314's order,
    # the queue wait, the pin state and #341's admission note are untouched, and the ledger keeps
    # counting and grouping exactly as it did before #475.
    drop_columns_if_present('requestlog', [
        'warm_wait_verdict', 'warm_wait_spared_server_id', 'warm_wait_ms', 'warm_wait_cost_ms',
        'warm_wait_drain_measured',
    ])
