"""a re-homed chain names the machine it left (#355)

Revision ID: c4f9a2e6b7d1
Revises: b3e8d1c7a4f2
Create Date: 2026-11-29 16:40:00.000000

"""
from __future__ import annotations

import sqlalchemy as sa

from llm_router.schema_migrations import (
    add_columns_if_missing,
    drop_columns_if_present,
)

revision = 'c4f9a2e6b7d1'
down_revision = 'b3e8d1c7a4f2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SPEC-C1's acting half (#355, ruled 2026-11-29): a chained turn whose pinned machine cannot serve
    # it at all — offline or switched off, its owner's account parked, or #99's availability mode now
    # blocking the chain's model there — continues cold on another machine that hosts the model, when
    # the request body carries the conversation. The four `chain_*` columns from #355's shadow half
    # already describe the body and the alternates; what a reader cannot yet tell from a served row is
    # whether the ruling was *acted on*, and the whole point of the ruling ("re-homed, never refused")
    # is unmeasurable without that. Two columns, both about the machine that is gone:
    #
    # `requestlog.chain_rehome_server_id` — the server the turn left. A bare id with no foreign key, as
    # `flip_pinned_server_id` is: the row outlives the server, and a chain that moved off a machine
    # later deleted must keep saying which one it left rather than pointing at nothing. The machine it
    # landed on needs no column — `server_id` on the same row names it.
    #
    # `requestlog.chain_rehome_reason` — which of the three ways the holder failed (`offline`,
    # `owner_parked`, `availability`), in `proxy/admission`'s existing vocabulary. Not derivable from
    # the status code: `sticky_target_unavailable` covers a box being rebooted and an account being
    # parked, and those two fixes are nothing alike.
    #
    # Both NULL on every turn that ran §6.8's pinned route and on every non-chained row, which reads
    # "did not move", never "could not have moved" (#66). No backfill: a router that never had the
    # behaviour never made the decision, and inventing a row for it would be inventing a re-home.
    # No new index — the read that wants these is a window scan over the ledger, the same one Analytics
    # already makes, and `chain_rehome_server_id` has no lookup-by-id consumer today.
    add_columns_if_missing('requestlog', [
        sa.Column('chain_rehome_server_id', sa.Integer(), nullable=True),
        sa.Column('chain_rehome_reason', sa.String(), nullable=True),
    ])


def downgrade() -> None:
    # Dropping these loses the ability to tell a served chain that moved from one that was pinned, and
    # with it the price the move paid — but nothing else changes. The re-home itself is a routing rule
    # behind `chain_rehome_enabled`, and a downgrade that left the rule in place while removing its
    # record would be the state this revision is written against, so the columns go with the rule.
    drop_columns_if_present('requestlog', ['chain_rehome_server_id', 'chain_rehome_reason'])
